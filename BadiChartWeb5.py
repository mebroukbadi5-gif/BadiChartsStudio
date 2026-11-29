#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
================================================================================
 BadiChartsStudio Web — Chart-Only Edition (BadiChartWeb.py)
================================================================================
 نسخة ويب من BadiChartsStudio_m62: نفس كود الاتصال + جلب قائمة العملات +
 جلب الشموع لكل الفريمات — حرفيًا كما في المستودع — بلا تطبيق Qt، فقط شارت
 في المتصفح نستطيع تطويره.

 التشغيل:
     python BadiChartWeb.py
 ثم يفتح المتصفح تلقائيًا على http://127.0.0.1:8765/
 تظهر بطاقة تسجيل الدخول في المتصفح — أدخل الإيميل وكلمة المرور، وبعد
 الاتصال نستطيع التبديل بين العملات والفريمات (S5..S30, M1..D1).

 ملاحظات:
 - الشموع تُجلب بنفس عدد الشموع وطرق الجلب من m62 (طريقة 1M الموازية،
   طريقة 5S الخاصة لفريمات الثواني، عمق 2000 لفريمات الثواني و700 للبقية).
 - PIN code (إن طلبته المنصة) يُدخل من نفس بطاقة الدخول.
 - المكتبة (BADI-CHARTS WebGL v2.38.2) هي نفسها المستخدمة في m62.
================================================================================
"""

import os
import re
import sys
import ssl
import json
import time
import urllib.parse
import struct
import logging
import asyncio
import calendar
import platform
import random
import threading
import itertools
import contextlib
from pathlib import Path
from enum import IntEnum
from collections import OrderedDict, defaultdict, deque
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Optional, Tuple

import certifi
import requests
import websocket
from requests import Session
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from bs4 import BeautifulSoup

try:
    import flask
    from flask import Flask, request as flask_request, Response
    HAS_FLASK = True
except Exception:
    HAS_FLASK = False

try:
    from fake_useragent import UserAgent
except Exception:
    UserAgent = None

# ==============================================================================
# SECTION 0: LOGGING & SSL / CONSTANTS
# ==============================================================================
def _prepare_logging():
    logging.basicConfig(level=logging.INFO)
    websocket_logger = logging.getLogger("websocket")
    websocket_logger.setLevel(logging.INFO)
    websocket_logger.addHandler(logging.NullHandler())

_prepare_logging()
logger = logging.getLogger(__name__)

cert_path = certifi.where()
os.environ['SSL_CERT_FILE'] = cert_path
os.environ['WEBSOCKET_CLIENT_CA_BUNDLE'] = cert_path
cacert = os.environ.get('WEBSOCKET_CLIENT_CA_BUNDLE')

ssl_context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
ssl_context.minimum_version = ssl.TLSVersion.TLSv1_2
ssl_context.load_verify_locations(cert_path)

USER_AGENT = "Mozilla/5.0 (X11; Ubuntu; Linux x86_64; rv:109.0) Gecko/20100101 Firefox/119.0"
base_dir = Path.cwd()
session_lock = threading.Lock()

# ==============================================================================
# SECTION 1.5: EVENT-DRIVEN WAIT PRIMITIVES (replaces asyncio.sleep polling)
# ==============================================================================
# pyquotex._api._waits — " " .
# polling timeout asyncio.sleep
# asyncio.Event .

async def wait_until(predicate: Callable[[], bool], *, timeout: float = 10.0,
                      poll_interval: float = 0.05) -> None:
    """ predicate() poll_interval True timeout.

 asyncio.TimeoutError . :
 while not condition:
 await asyncio.sleep(X)
 latency X poll_interval (50ms ).
 """
    async def _loop():
        while not predicate():
            await asyncio.sleep(poll_interval)
    await asyncio.wait_for(_loop(), timeout=timeout)


async def wait_for_first_event(*events: asyncio.Event, timeout: float = 10.0) -> int:
    """ event index. TimeoutError .

 :
 for _ in range(100):
 if cond_a: return A
 if cond_b: return B
 await asyncio.sleep(0.1)
 """
    if not events:
        raise ValueError("wait_for_first_event requires at least one event")
    tasks = [asyncio.ensure_future(e.wait()) for e in events]
    try:
        done, pending = await asyncio.wait(tasks, timeout=timeout,
                                           return_when=asyncio.FIRST_COMPLETED)
        for t in pending:
            t.cancel()
        for i, t in enumerate(tasks):
            if t in done and t.result() and not t.cancelled():
                return i
        # timeout
        raise asyncio.TimeoutError()
    except asyncio.CancelledError:
        for t in tasks:
            if not t.done():
                t.cancel()
        raise


def _schedule_event_set(event: Optional[asyncio.Event],
                        loop: Optional[asyncio.AbstractEventLoop]) -> None:
    """ asyncio.Event thread ( websocket thread).

 run_coroutine_threadsafe coroutine 
 callback loop thread-safe loop.call_soon_threadsafe.
 """
    if event is None or loop is None:
        return
    try:
        if not loop.is_closed() and loop.is_running():
            loop.call_soon_threadsafe(event.set)
    except RuntimeError:
        # loop —
        pass


# ==============================================================================
# SECTION 2: CONSTANTS & SESSION
# ==============================================================================
USER_AGENT = "Mozilla/5.0 (X11; Ubuntu; Linux x86_64; rv:109.0) Gecko/20100101 Firefox/119.0"
base_dir = Path.cwd()
session_lock = threading.Lock()


def resource_path(relative_path: str) -> Path:
    global base_dir
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        base_dir = Path(sys._MEIPASS)
    return base_dir / relative_path


def load_session(email: str, user_agent: str = None) -> dict:
    if user_agent is None:
        try: user_agent = UserAgent().random
        except Exception: user_agent = USER_AGENT
    output_file = Path(resource_path("session.json"))
    with session_lock:
        all_sessions = {}
        if output_file.exists():
            try: all_sessions = json.loads(output_file.read_text())
            except json.JSONDecodeError: pass
        else:
            output_file.parent.mkdir(exist_ok=True, parents=True)
        if email not in all_sessions:
            all_sessions[email] = {"cookies": None, "token": None, "user_agent": user_agent}
        output_file.write_text(json.dumps(all_sessions, indent=4))
        return all_sessions.get(email)



def update_session(email: str, d: dict) -> dict:
    output_file = Path(resource_path("session.json"))
    with session_lock:
        current_sessions = {}
        if output_file.exists():
            try: current_sessions = json.loads(output_file.read_text())
            except json.JSONDecodeError: pass
        else:
            output_file.parent.mkdir(exist_ok=True, parents=True)
        current_sessions[email] = d
        output_file.write_text(json.dumps(current_sessions, indent=4))
        return current_sessions.get(email)

# ==============================================================================
# SECTION 3: HTTP NAVIGATOR (PROVEN WORKING METHOD)
# ==============================================================================
retry_strategy = Retry(
    total=3, backoff_factor=1,
    status_forcelist=[429, 500, 502, 503, 504, 104],
    allowed_methods=["HEAD", "POST", "PUT", "GET", "OPTIONS"],
)


class CipherSuiteAdapter(HTTPAdapter):
    __attrs__ = ['ssl_context', 'max_retries', 'config', '_pool_connections', '_pool_maxsize', '_pool_block', 'source_address']
    def __init__(self, *args, **kwargs):
        self.ssl_context = kwargs.pop('ssl_context', None)
        self.cipherSuite = kwargs.pop('cipherSuite', 'ECDHE-ECDSA-AES128-GCM-SHA256:ECDHE-RSA-AES128-GCM-SHA256:ECDHE-ECDSA-AES256-GCM-SHA384:ECDHE-RSA-AES256-GCM-SHA384:ECDHE-ECDSA-CHACHA20-POLY1305:ECDHE-RSA-CHACHA20-POLY1305:DHE-RSA-AES128-GCM-SHA256:DHE-RSA-AES256-GCM-SHA384')
        self.source_address = kwargs.pop('source_address', None)
        self.server_hostname = kwargs.pop('server_hostname', None)
        self.ecdhCurve = kwargs.pop('ecdhCurve', 'prime256v1')
        if not self.ssl_context:
            self.ssl_context = ssl.create_default_context(ssl.Purpose.SERVER_AUTH)
            self.ssl_context.orig_wrap_socket = self.ssl_context.wrap_socket
            self.ssl_context.wrap_socket = self.wrap_socket
        if self.server_hostname:
            self.ssl_context.server_hostname = self.server_hostname
        if self.cipherSuite:
            self.ssl_context.set_ciphers(self.cipherSuite)
            self.ssl_context.set_ecdh_curve(self.ecdhCurve)
            self.ssl_context.minimum_version = ssl.TLSVersion.TLSv1_2
            self.ssl_context.maximum_version = ssl.TLSVersion.TLSv1_3
        super().__init__(**kwargs)

    def wrap_socket(self, *args, **kwargs):
        if hasattr(self.ssl_context, 'server_hostname') and self.ssl_context.server_hostname:
            kwargs['server_hostname'] = self.ssl_context.server_hostname
            self.ssl_context.check_hostname = False
        else:
            self.ssl_context.check_hostname = True
        return self.ssl_context.orig_wrap_socket(*args, **kwargs)

    def init_poolmanager(self, *args, **kwargs):
        kwargs['ssl_context'] = self.ssl_context
        kwargs['source_address'] = self.source_address
        return super().init_poolmanager(*args, **kwargs)

class Browser(Session):
    def __init__(self, *args, **kwargs):
        self.response = None
        self.default_headers = None
        self.ecdhCurve = kwargs.pop('ecdhCurve', 'prime256v1')
        self.cipherSuite = kwargs.pop('cipherSuite', 'ECDHE-ECDSA-AES128-GCM-SHA256:ECDHE-RSA-AES128-GCM-SHA256:ECDHE-ECDSA-AES256-GCM-SHA384:ECDHE-RSA-AES256-GCM-SHA384:ECDHE-ECDSA-CHACHA20-POLY1305:ECDHE-RSA-CHACHA20-POLY1305:DHE-RSA-AES128-GCM-SHA256:DHE-RSA-AES256-GCM-SHA384')
        self.source_address = kwargs.pop('source_address', None)
        self.server_hostname = kwargs.pop('server_hostname', None)
        self.proxies = kwargs.pop('proxies', None)
        super().__init__(*args, **kwargs)
        self.headers.update(self.get_headers())
        self.mount('https://', CipherSuiteAdapter(ecdhCurve=self.ecdhCurve, cipherSuite=self.cipherSuite, server_hostname=self.server_hostname, source_address=self.source_address, ssl_context=ssl_context, max_retries=retry_strategy))

    def __enter__(self): return self
    def __exit__(self, exc_type, exc_val, exc_tb): self.close()
    async def __aenter__(self): return self
    async def __aexit__(self, exc_type, exc_val, exc_tb): self.__exit__(exc_type, exc_val, exc_tb)

    def get_headers(self):
        self.default_headers = {"User-Agent": USER_AGENT}
        return self.default_headers

    def set_headers(self, headers=None):
        self.headers.update(self.default_headers)
        if headers: self.headers.update(headers)

    def get_cookies(self):
        return '; '.join(f'{i.name}={i.value}' for i in self.cookies)

    def get_soup(self):
        if self.response and not self.response.ok: raise RuntimeError(self.response.reason)
        return BeautifulSoup(self.response.content, "html.parser")

    def send_request(self, method, url, headers=None, **kwargs):
        merged_headers = self.headers.copy()
        if headers: merged_headers.update(headers)
        if self.proxies: kwargs['proxies'] = self.proxies
        self.response = self.request(method, url, headers=merged_headers, **kwargs)
        return self.response

# ==============================================================================
# SECTION 4: HTTP LOGIN & SETTINGS  (PIN يأتي من بطاقة المتصفح عبر WEB_BRIDGE)
# ==============================================================================
class WebInputBridge:
    """بطاقة الدخول في المتصفح تملأ هذه الطوابير (إيميل/كلمة مرور/رمز PIN)."""
    def __init__(self):
        self._lock = threading.Lock()
        self._answers = {}      # kind -> str
        self._events = {}       # kind -> threading.Event

    def ask_input(self, kind: str, prompt: str = "") -> str:
        with self._lock:
            ev = self._events.setdefault(kind, threading.Event())
            ev.clear()
            prompt_entry[kind] = prompt
        pending_input["kind"] = kind
        pending_input["prompt"] = prompt
        pending_input["waiting"] = True
        ev.wait(timeout=600.0)
        with self._lock:
            return str(self._answers.pop(kind, "") or "")

    def submit(self, kind: str, value: str):
        with self._lock:
            self._answers[kind] = value
            ev = self._events.setdefault(kind, threading.Event())
        ev.set()

WEB_BRIDGE = WebInputBridge()
pending_input = {"kind": None, "prompt": "", "waiting": False}

class Login(Browser):
    url = ""
    cookies = None
    ssid = None
    base_url = 'quotex.com'
    https_base_url = f'https://{base_url}'

    def __init__(self, api, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.api = api
        if not getattr(api, 'host', None):
            pass  # keep the hard-coded fallback
        else:
            self.base_url = api.host
            self.https_base_url = f'https://{self.base_url}'
        self.headers = self.get_headers()
        self.full_url = f"{self.https_base_url}/{api.lang}"

    def get_token(self):
        self.headers["Connection"] = "keep-alive"
        self.headers["Accept-Encoding"] = "gzip, deflate, br"
        self.headers["Accept-Language"] = "pt-BR,pt;q=0.8,en-US;q=0.5,en;q=0.3"
        self.headers["Accept"] = "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8"
        self.headers["Referer"] = f"{self.full_url}/sign-in"
        self.headers["Upgrade-Insecure-Requests"] = "1"
        self.headers["Sec-Ch-Ua-Mobile"] = "?0"
        self.headers["Sec-Ch-Ua-Platform"] = '"Linux"'
        self.headers["Sec-Fetch-Site"] = "same-origin"
        self.headers["Sec-Fetch-User"] = "?1"
        self.headers["Sec-Fetch-Dest"] = "document"
        self.headers["Sec-Fetch-Mode"] = "navigate"
        self.headers["Dnt"] = "1"
        self.send_request("GET", f"{self.full_url}/sign-in/modal/")
        html = self.get_soup()
        match = html.find("input", {"name": "_token"})
        return None if not match else match.get("value")

    async def awaiting_pin(self, data, input_message):
        self.headers["Content-Type"] = "application/x-www-form-urlencoded"
        self.headers["Referer"] = f"{self.full_url}/sign-in/modal"
        data["keep_code"] = 1
        try:
            code = WEB_BRIDGE.ask_input("pin", input_message)
            if not code.isdigit():
                print("Please enter a valid code.")
                await self.awaiting_pin(data, input_message)
            data["code"] = code
        except KeyboardInterrupt:
            print("\nClosing program.")
            sys.exit()
        await asyncio.sleep(1)
        self.send_request(method="POST", url=f"{self.full_url}/sign-in/modal", data=data)

    def get_profile(self):
        self.response = self.send_request(method="GET", url=f"{self.full_url}/trade")
        if self.response:
            script = self.get_soup().find_all("script", {"type": "text/javascript"})
            script = script[0].get_text() if script else "{}"
            match = script.strip().replace(";", "").replace("window.settings = ", "")
            self.cookies = self.get_cookies()
            try:
                settings_dict = json.loads(match)
                self.ssid = settings_dict.get("token")
            except json.JSONDecodeError:
                self.ssid = None
            self.api.session_data["cookies"] = self.cookies
            self.api.session_data["token"] = self.ssid
            self.api.session_data["user_agent"] = self.headers["User-Agent"]
            update_session(self.api.username, self.api.session_data)
            return self.response, settings_dict if self.ssid else None
        return None, None

    async def _post(self, data):
        self.response = self.send_request(method="POST", url=f"{self.full_url}/sign-in/", data=data)
        required_keep_code = self.get_soup().find("input", {"name": "keep_code"})
        if required_keep_code:
            auth_body = self.get_soup().find("main", {"class": "auth__body"})
            input_message = f'{auth_body.find("p").text}: ' if auth_body.find("p") else "Enter the PIN code sent to your email: "
            await self.awaiting_pin(data, input_message)
            await asyncio.sleep(1)
            return self.success_login()
        return self.success_login()

    def success_login(self):
        if "trade" in str(self.response.url):
            return True, "Login successful."
        soup = self.get_soup()
        not_available = soup.select_one("#tab-1 > div > div.modal-sign__not-avalible__title")
        if not_available: return False, f"Service unavailable: {not_available.get_text(strip=True)}"
        error = soup.select_one("#tab-1 form > div:nth-child(2) > div")
        msg = error.get_text(strip=True) if error else "Unknown error"
        return False, f"Login failed. {msg}"

    async def __call__(self, username, password, user_data_dir=None):
        data = {"_token": self.get_token(), "email": username, "password": password, "remember": 1}
        status, msg = await self._post(data)
        if status: self.get_profile()
        return status, msg

class Settings(Browser):
    def __init__(self, api):
        super().__init__()
        self.set_headers()
        self.api = api
        self.headers = self.get_headers()

# ==============================================================================
# SECTION 5: WEBSOCKET CLIENT & STATE
# ==============================================================================
class WebsocketStatus(IntEnum):
    DISCONNECTED = 0
    CONNECTED = 1
    CONNECTING = 2
    ERROR = -1

class AuthStatus(IntEnum):
    NOT_AUTHENTICATED = 0
    AUTHENTICATING = 1
    AUTHENTICATED = 2
    FAILED = -1


class ConnectionState:
    def __init__(self):
        self.SSID = None
        self.status = WebsocketStatus.DISCONNECTED
        self.auth_status = AuthStatus.NOT_AUTHENTICATED
        self.ssl_Mutual_exclusion = False
        self.ssl_Mutual_exclusion_write = False
        self.check_rejected_connection = False
        self.check_accepted_connection = False
        self.check_websocket_if_error = False
        self.check_websocket_if_connect = None
        self.websocket_error_reason = None

        # ===== EVENT-DRIVEN ADDITIONS =====
        # asyncio polling. lazily async context
        # init_events() "no running event loop" .
        self.ws_connected_event: Optional[asyncio.Event] = None
        self.ws_closed_event: Optional[asyncio.Event] = None
        self.auth_accepted_event: Optional[asyncio.Event] = None
        self.auth_rejected_event: Optional[asyncio.Event] = None
        self.ws_error_event: Optional[asyncio.Event] = None
        # loop websocket thread
        self._loop: Optional[asyncio.AbstractEventLoop] = None

    def init_events(self) -> None:
        """ loop . async context."""
        if self.ws_connected_event is None:
            self.ws_connected_event = asyncio.Event()
        if self.ws_closed_event is None:
            self.ws_closed_event = asyncio.Event()
        if self.auth_accepted_event is None:
            self.auth_accepted_event = asyncio.Event()
        if self.auth_rejected_event is None:
            self.auth_rejected_event = asyncio.Event()
        if self.ws_error_event is None:
            self.ws_error_event = asyncio.Event()
        try:
            self._loop = asyncio.get_running_loop()
        except RuntimeError:
            self._loop = None

    def reset_events(self) -> None:
        """ ."""
        for ev in (self.ws_connected_event, self.ws_closed_event,
                   self.auth_accepted_event, self.auth_rejected_event,
                   self.ws_error_event):
            if ev is not None:
                ev.clear()

    # wrappers thread (websocket thread)
    def signal_ws_connected(self) -> None:
        _schedule_event_set(self.ws_connected_event, self._loop)

    def signal_ws_closed(self) -> None:
        _schedule_event_set(self.ws_closed_event, self._loop)

    def signal_auth_accepted(self) -> None:
        _schedule_event_set(self.auth_accepted_event, self._loop)

    def signal_auth_rejected(self) -> None:
        _schedule_event_set(self.auth_rejected_event, self._loop)

    def signal_ws_error(self) -> None:
        _schedule_event_set(self.ws_error_event, self._loop)


def _is_tick_row(row):
    """v3.0.18: هل هذا الصف تيك سعر حقيقي [أصل، وقت، سعر، اتجاه]؟

    حارس v3.0.17 المفكوك (≥3 عناصر وأولها نص) كان يمرر صفوف رسائل أخرى —
    أبرزها قائمة الأدوات (صفوفها ≥6 عناصر تبدأ باسم الأصل وتحمل ميتاداتا
    أعلام/أرباح وليست وقت/سعر) — فتتسرب إلى tick_buffers و realcandles
    وتُدفع للشمعة الحية كأسعار غريبة تسبب حركتها العشوائية. شكل التيك على
    هذه المنصة 4 عناصر بالضبط (نفس حارس message[0] الأصلي len == 4) مع
    وقت وسعر رقميين حقيقيين."""
    return (isinstance(row, list) and len(row) == 4 and isinstance(row[0], str)
            and isinstance(row[1], (int, float)) and isinstance(row[2], (int, float))
            and not isinstance(row[1], bool) and not isinstance(row[2], bool))


def _ws_fire_tick(asset, m):
    """v3.0.14 (أمر المالك: «تحديث السعر ضعيف … بكل تيكس يصل»): رسالة سعر وصلت
    الآن من المنصة — تُدفع فورًا إلى التطبيق عبر tick_cb (حدثي 100%، بلا أي
    انتظار بولر). آمنة: لا ترفع أبدًا، ولا شيء عند غياب الجسر."""
    try:
        _b = globals().get("WEB_BRIDGE")
        _cb = getattr(_b, "tick_cb", None) if _b is not None else None
        if _cb is None or m is None or len(m) < 3:
            return
        # v3.0.20: سجّل أحدث قيمة رآها مسار التيك في مظروف الجسر (_note_live_tick)
        # قبل الدفع — البولر يستخدمه حمايةً للشمعة الحية من أي رجوع للخلف
        try:
            _b._note_live_tick(str(asset), int(m[1]), float(m[2]))
        except Exception:
            pass
        _cb(json.dumps({"asset": str(asset), "ts": int(m[1]), "price": float(m[2])},
                       separators=(",", ":")))
    except Exception:
        pass


class WebsocketClient:
    def __init__(self, api):
        self.api = api
        self.state = api.state
        self.headers = {
            "User-Agent": self.api.session_data.get("user_agent", USER_AGENT),
            "Origin": self.api.https_url,
            "Host": f"ws2.{self.api.host}",
        }
        self.wss = websocket.WebSocketApp(
            self.api.wss_url,
            on_message=self.on_message,
            on_error=self.on_error,
            on_close=self.on_close,
            on_open=self.on_open,
            on_ping=self.on_ping,
            on_pong=self.on_pong,
            header=self.headers,
            cookie=self.api.session_data.get("cookies"),
        )

    def on_message(self, wss, msg):
        self.state.ssl_Mutual_exclusion = True
        # ===== STALE-WATCHDOG: =====
        # watchdog .
        try:
            if self.api is not None:
                self.api.last_message_at = time.time()
        except Exception:
            pass
        try:
            msg_str = msg.decode("utf-8", errors="ignore") if isinstance(msg, bytes) else str(msg)

            if msg_str == "2":
                try:
                    self.wss.send("3")
                except Exception:
                    pass
                self.state.ssl_Mutual_exclusion = False
                return
            if msg_str == "3":
                self.state.ssl_Mutual_exclusion = False
                return

            # ===== v52: مُجمّع الردود المجزأة (إصلاح جذر لقائمة العملات) =====
            # الردود المسبوقة بصيغة socket.io (451-["instruments/list",[...]]) ضخمة
            # وقد يقسمها الخادم على عدة إطارات websocket. نجمّع الأجزاء حتى يكتمل
            # JSON ثم نسلّم النص الكامل لبقية المعالجة كما هو.
            _acc = getattr(self, "_frag_buffer", "") or ""
            _candidate = (_acc + msg_str) if _acc else msg_str
            if _acc:
                self._frag_buffer = ""
            if (re.match(r"^(\d{1,4})(-?)\[", _candidate)
                    or (_candidate not in ("0", "40", "41") and re.match(r"^\d{1,4}-?$", _candidate))):
                _complete = False
                _ai = _candidate.find("[")
                if _ai != -1:
                    try:
                        json.loads(_candidate[_ai:]); _complete = True
                    except Exception:
                        _complete = False
                if not _complete:
                    if not _acc:
                        self._frag_started_at = time.time()
                    if (len(_candidate) <= 32 * 1024 * 1024
                            and time.time() - getattr(self, "_frag_started_at", time.time()) < 60.0):
                        self._frag_buffer = _candidate
                        self.state.ssl_Mutual_exclusion = False
                        return
                    self._frag_buffer = ""
            msg_str = _candidate

            # ===== v52: التقاط placeholder الردود الضخمة (طريقة pyquotex الرسمية) =====
            # الخادم يعلن أولاً: 51-["instruments/list",{"_placeholder":true,"num":0}]
            # ثم يرسل الحمولة الفعلية في إطار منفصل بلا تسمية. نحفظ الإعلان في
            # _temp_status وننتظر الحمولة في فرع الاستقبال أدناه.
            if (msg_str and msg_str[0].isdigit() and "51-" in msg_str and "_placeholder" in msg_str):
                self.api._temp_status = msg_str
                self.state.ssl_Mutual_exclusion = False
                return

            if "authorization/reject" in msg_str:
                logger.warning("Token rejected.")
                self.state.check_rejected_connection = True
                self.state.auth_status = AuthStatus.FAILED
                # ===== EVENT-DRIVEN FIX =====
                self.state.signal_auth_rejected()
            elif "s_authorization" in msg_str:
                self.state.check_accepted_connection = True
                self.state.check_rejected_connection = False
                self.state.auth_status = AuthStatus.AUTHENTICATED
                self.state.status = WebsocketStatus.CONNECTED
                print("\n" + "="*60)
                print("Connected to server successfully")
                print("="*60 + "\n")
                # ===== EVENT-DRIVEN FIX =====
                self.state.signal_auth_accepted()

            # ===== v52: INSTRUMENTS LIST — الرد المباشر على 42["instruments/get"] =====
            # الرد يصل بصيغة 451-["instruments/list",[...]] — نلتطه، نخزنه في
            # self.api.instruments ونوقّظ كل من ينتظر instruments_ready.
            if "instruments/list" in msg_str:
                try:
                    _idx = msg_str.find('["')
                    if _idx != -1:
                        _payload = json.loads(msg_str[_idx:])
                        _data = _payload[1] if isinstance(_payload, list) and len(_payload) >= 2 else None
                        if isinstance(_data, dict) and "list" in _data:
                            _data = _data["list"]
                        if isinstance(_data, list) and _data:
                            self.api.instruments = _data
                            _loop = getattr(self.api, "_async_loop", None)
                            if _loop is not None and _loop.is_running():
                                asyncio.run_coroutine_threadsafe(
                                    self.api.event_registry.set_event("instruments_ready", _data), _loop)
                except Exception as _e:
                    logger.debug(f"instruments/list parse error: {_e}")

            # ===== v52: استقبال الحمولة الحقيقية بعد 51-placeholder (pyquotex الرسمية) =====
            # الإطار التالي غير المسبوق (يبدأ بـ [ أو {) هو حمولة الأصول الفعلية:
            # إما قائمة صفوف خام [[...],...] أو {"list":[...]}. نحللها من أول قوس،
            # نخزنها في api.instruments، نوقّظ instruments_ready، ونمسح الإعلان.
            if (getattr(self.api, "_temp_status", "") and "instruments/list" in self.api._temp_status
                    and msg_str and not msg_str[0].isdigit()):
                try:
                    _si = next((i for i, ch in enumerate(msg_str) if ch in "[{"), -1)
                    if _si != -1:
                        _pdata = json.loads(msg_str[_si:])
                        if isinstance(_pdata, list) and len(_pdata) == 1:
                            _pdata = _pdata[0]
                        _idata = _pdata["list"] if isinstance(_pdata, dict) and "list" in _pdata else _pdata
                        if (isinstance(_idata, list) and _idata
                                and isinstance(_idata[0], (list, tuple)) and len(_idata[0]) >= 6):
                            self.api.instruments = _idata
                            _loop = getattr(self.api, "_async_loop", None)
                            if _loop is not None and _loop.is_running():
                                asyncio.run_coroutine_threadsafe(
                                    self.api.event_registry.set_event("instruments_ready", _idata), _loop)
                            self.api._temp_status = ""
                except Exception as _e:
                    logger.debug(f"instruments payload parse error: {_e}")

            message = None
            if len(msg_str) > 1 and msg_str[1] in ('[', '{'):
                try:
                    message = json.loads(msg_str[1:])
                except Exception:
                    pass

            if message is not None:
                self._process_message_and_raise_events(message)

            if str(msg_str) == "41":
                self.state.check_websocket_if_connect = 0
        except Exception as e:
            logger.error("Unhandled error in on_message: %s", e)
        self.state.ssl_Mutual_exclusion = False

    def _process_message_and_raise_events(self, message):
        try:
            loop = self.api._async_loop
            if loop is None or not loop.is_running():
                return

            if isinstance(message, dict):
                asset = message.get("asset")
                if asset and (message.get("candles") or message.get("data") or message.get("history")):
                    self.api.candle_v2_data[asset] = message
                    self.api.candles.candles_data = message.get("candles") or message.get("data") or message.get("history")

                    asyncio.run_coroutine_threadsafe(
                        self.api.event_registry.set_event(f'candles_ready_{asset}', message),
                        loop
                    )

                    index = message.get("index")
                    if index is not None:
                        asyncio.run_coroutine_threadsafe(
                            self.api.event_registry.set_event(f'candles_ready_{asset}_{index}', message),
                            loop
                        )

            if isinstance(message, dict) and (message.get("liveBalance") or message.get("demoBalance")):
                self.api.account_balance = message

            if isinstance(message, list) and len(message) > 0 and isinstance(message[0], list):
                # v3.0.17 (fix 2, أمر المالك): كانت الرسالة تُختزل إلى صفها
                # الأول (message[0]) فتُهمل بقية الصفوف، ولا يُخزَّن سوى آخر
                # تيك لكل أصل فيُكتب فوق الأقدم إن انشغلت حلقة القراءة.
                # v3.0.18: الحارس الصارم _is_tick_row — حارس «≥3 عناصر»
                # المفكوك كان يدع صفوف رسائل أخرى (قائمة الأدوات صفوفها ≥6
                # عناصر تحمل ميتاداتا لا وقت/سعر) تتسرب إلى الطوابير فتُدفع
                # أسعار غريبة إلى الشمعة الحية
                for row in message:
                    if _is_tick_row(row):
                        self.api.realtime_candles[row[0]] = row
                        self.api.tick_buffers.setdefault(row[0], deque(maxlen=5000)).append(row)
                        # v3.0.14 (أمر المالك: «يجب ان يكون بكل تيكس يصل وليس
                        # كل 1 ثانية»): الدفع الفوري للصفحة — الآن لكل صف في
                        # الرسالة، لا لصفها الأول فقط
                        _ws_fire_tick(row[0], row)
        except Exception as e:
            logger.debug(f"Error processing message: {e}")

    def on_error(self, wss, error):
        global CONNECTION_ALIVE
        logger.error(error)
        self.state.websocket_error_reason = str(error)
        self.state.check_websocket_if_error = True
        self.state.status = WebsocketStatus.ERROR
        self.state.check_accepted_connection = False
        # ===== EVENT-DRIVEN FIX =====
        self.state.signal_ws_error()
        try:
            CONNECTION_ALIVE = False
        except Exception:
            pass

    def on_open(self, wss):
        logger.info("Websocket client connected.")
        self.state.check_websocket_if_connect = 1
        self.state.status = WebsocketStatus.CONNECTED
        # ===== EVENT-DRIVEN FIX =====
        self.state.signal_ws_connected()
        asset_name = self.api.current_asset or "EURUSD"
        period = self.api.current_period or 60
        self.wss.send('42["tick"]')
        self.wss.send('42["indicator/list"]')
        self.wss.send('42["drawing/load"]')
        self.wss.send('42["pending/list"]')
        self.wss.send(f'42["instruments/update",{{"asset":"{asset_name}","period":{period}}}]')
        self.wss.send(f'42["depth/follow","{asset_name}"]')
        self.wss.send('42["chart_notification/get"]')
        self.wss.send('42["instruments/get"]')
        self.wss.send('42["tick"]')

    def on_close(self, wss, close_status_code, close_msg):
        global CONNECTION_ALIVE
        logger.info("Websocket connection closed.")
        self.state.check_websocket_if_connect = 0
        self.state.status = WebsocketStatus.DISCONNECTED
        self.state.check_accepted_connection = False
        # ===== EVENT-DRIVEN FIX =====
        self.state.signal_ws_closed()
        try:
            CONNECTION_ALIVE = False
        except Exception:
            pass

    def on_ping(self, wss, ping_msg): pass
    def on_pong(self, wss, pong_msg): pass

# ==============================================================================
# SECTION 6: QUOTEX API CORE
# ==============================================================================


# ==============================================================================
# SECTION 6: QUOTEX API CORE
# ==============================================================================
class CandlesObj:
    def __init__(self): self.__candles_data = None
    @property
    def candles_data(self): return self.__candles_data
    @candles_data.setter
    def candles_data(self, candles_data): self.__candles_data = candles_data


class EventRegistry:
    def __init__(self):
        self._events: Dict[str, asyncio.Event] = {}
        self._data: Dict[str, Any] = {}
        self._lock = asyncio.Lock()

    async def get_event(self, key: str) -> asyncio.Event:
        async with self._lock:
            if key not in self._events:
                self._events[key] = asyncio.Event()
            return self._events[key]

    async def set_event(self, key: str, data: Any = None):
        async with self._lock:
            if key not in self._events:
                self._events[key] = asyncio.Event()
            self._data[key] = data
            self._events[key].set()

    async def wait_event(self, key: str, timeout: float = 30.0) -> Any:
        event = await self.get_event(key)
        try:
            await asyncio.wait_for(event.wait(), timeout=timeout)
            return self._data.get(key)
        except asyncio.TimeoutError:
            return None

    async def clear_event(self, key: str):
        async with self._lock:
            if key in self._events:
                self._events[key].clear()
            if key in self._data:
                del self._data[key]


class QuotexAPI:
    def __init__(self, host, username, password, lang, proxies=None, user_data_dir="."):
        self.state = ConnectionState()
        self.trace_ws = False
        self.current_asset = None
        self.current_period = None
        self.account_balance = None
        self.account_type = 1
        self.instruments = None
        self.host = host
        self.https_url = f"https://{host}"
        self.wss_url = f"wss://ws2.{host}/socket.io/?EIO=3&transport=websocket"
        self.websocket_thread = None
        self.websocket_client = None
        self.username = username
        self.password = password
        self.proxies = proxies
        self.lang = lang
        self.user_data_dir = user_data_dir
        self.session_data = {}
        self.browser = Browser()
        self.browser.set_headers()
        self.settings = Settings(self)
        self.candles = CandlesObj()
        self.candle_v2_data = {}
        self.realtime_price = defaultdict(list)
        self.realtime_candles = {}
        # v3.0.17 (fix 2, أمر المالك): طابور ticks لكل أصل — كان يُخزَّن آخر
        # تيك فقط فيُكتب فوقه إن تأخرت قراءة الحلقة، وتُهمل الصفوف الإضافية
        # في نفس رسالة الويبسوكيت بالكامل
        self.tick_buffers = {}
        self.event_registry = EventRegistry()
        self._async_loop: Optional[asyncio.AbstractEventLoop] = None
        self._temp_status = ""
        # ===== STALE-WATCHDOG ADDITION =====
        # WS . watchdog
        # .
        self.last_message_at: float = time.time()
        # ===== FIX 7: Rate Limiter ( ) =====
        # . rate limiter
        # keepalive + watchdog.
        # rate limiter (15ms = ~66 req/s) bursts .
        self._ws_send_times: list[float] = []
        self._ws_min_interval: float = 0.015  # 15ms ( )
        self._ws_max_per_window: int = 100    # 100 / ()
        self._ws_window: float = 1.0          # 1
        self._throttle_multiplier: float = 1.0  # = 1.0 ( auto-throttle)
        self._last_send_at: float = 0.0

    @property
    def login(self): return Login(self)

    def _apply_rate_limit(self) -> None:
        """ rate limiting WS — .

 - (_ws_min_interval * _throttle_multiplier)
 - (_ws_max_per_window / _throttle_multiplier)
 """
        now = time.time()
        # 1)
        min_interval = self._ws_min_interval * self._throttle_multiplier
        if self._last_send_at > 0:
            elapsed = now - self._last_send_at
            if elapsed < min_interval:
                time.sleep(min_interval - elapsed)
                now = time.time()
        # 2)
        window_size = self._ws_window * self._throttle_multiplier
        cutoff = now - window_size
        self._ws_send_times = [t for t in self._ws_send_times if t >= cutoff]
        # 3)
        if len(self._ws_send_times) >= self._ws_max_per_window:

            sleep_for = (self._ws_send_times[0] + window_size) - now
            if sleep_for > 0:
                time.sleep(sleep_for)
                now = time.time()
                cutoff = now - window_size
                self._ws_send_times = [t for t in self._ws_send_times if t >= cutoff]
        # 4)
        self._ws_send_times.append(now)
        self._last_send_at = now

    def increase_throttle(self, factor: float = 2.0, max_multiplier: float = 8.0) -> None:
        """ ( ).
 => => => .
 """
        new_multiplier = min(self._throttle_multiplier * factor, max_multiplier)
        if new_multiplier != self._throttle_multiplier:
            self._throttle_multiplier = new_multiplier
            logger.info(f" Throttle increased to {new_multiplier}x (rate limit stress)")

    def decrease_throttle(self, factor: float = 0.5, min_multiplier: float = 1.0) -> None:
        """ ( )."""
        new_multiplier = max(self._throttle_multiplier * factor, min_multiplier)
        if new_multiplier != self._throttle_multiplier:
            self._throttle_multiplier = new_multiplier
            logger.info(f" Throttle restored to {new_multiplier}x")

    def send_websocket_request(self, data, no_force_send=True):
        # ===== FIX: busy-wait -> sleep + try/finally =====
        if no_force_send:
            deadline = time.time() + 5.0  # 5s
            while (self.state.ssl_Mutual_exclusion or self.state.ssl_Mutual_exclusion_write):
                if time.time() > deadline:
                    # — . .
                    break
                time.sleep(0.001)  # `pass` — CPU
        # ===== FIX 6: rate limit =====
        # : heartbeat messages ("2" "42[\"tick\"]" "42[\"instruments/get\"]")
        # rate limit — keepalive.
        is_heartbeat = (
            data == "2" or
            data == '42["tick"]' or
            data == '42["instruments/get"]' or
            'pending/list' in data or
            'indicator/list' in data or
            'drawing/load' in data
        )
        if not is_heartbeat:
            try:
                self._apply_rate_limit()
            except Exception:
                # rate limiter
                pass
        self.state.ssl_Mutual_exclusion_write = True
        try:
            if self.websocket_client and self.websocket_client.wss:
                self.websocket_client.wss.send(data)
        finally:
            # ===== FIX: flag =====
            self.state.ssl_Mutual_exclusion_write = False

    def subscribe_realtime_candle(self, asset, period):
        self.realtime_price[asset] = []
        self.realtime_candles[asset] = {}
        data = f'42["instruments/update", {json.dumps({"asset": asset, "period": period})}]'
        return self.send_websocket_request(data)

    def follow_candle(self, asset):
        return self.send_websocket_request(f'42["depth/follow", {json.dumps(asset)}]')

    def chart_notification(self, asset):
        return self.send_websocket_request(f'42["chart_notification/get", {json.dumps({"asset": asset, "version": "1.0.0"})}]')

    def get_candles_ws(self, asset, index, time_val, offset, period):
        payload = {"asset": asset, "index": index, "time": time_val, "offset": offset, "period": period}
        data = f'42["history/load",{json.dumps(payload)}]'
        return self.send_websocket_request(data)

    async def authenticate(self):
        async with self.login as login:
            status, msg = await login(self.username, self.password, self.user_data_dir)
        if status:
            self.state.SSID = self.session_data.get("token")
        return status, msg

    async def start_websocket(self):
        self.state.check_websocket_if_connect = None
        self.state.check_websocket_if_error = False
        self.state.websocket_error_reason = None
        # ===== EVENT-DRIVEN FIX =====
        # +
        self.state.init_events()
        self.state.reset_events()
        # loop ( reconnect)
        try:
            self.state._loop = asyncio.get_running_loop()
        except RuntimeError:
            self.state._loop = None

        if not self.state.SSID:
            await self.authenticate()
        self.websocket_client = WebsocketClient(self)
        payload = {
            "suppress_origin": True, "ping_interval": 24, "ping_timeout": 20, "ping_payload": "2",
            "origin": self.https_url, "host": f"ws2.{self.host}",
            "sslopt": {"check_hostname": True, "cert_reqs": ssl.CERT_REQUIRED, "ca_certs": cacert, "context": ssl_context},
        }
        if platform.system() == "Linux":
            payload["sslopt"]["ssl_version"] = ssl.PROTOCOL_TLS
        self.websocket_thread = threading.Thread(target=self.websocket_client.wss.run_forever, kwargs=payload)
        self.websocket_thread.daemon = True
        self.websocket_thread.start()

        # ===== EVENT-DRIVEN FIX =====
        # polling:
        # for _ in range(100):
        # if self.state.check_websocket_if_error: return False, ...
        # elif self.state.check_websocket_if_connect == 1: return True, ...
        # elif self.state.check_rejected_connection: return False, "Token Rejected."
        # await asyncio.sleep(0.1)
        # : connected, rejected, error, closed
        try:
            idx = await wait_for_first_event(
                self.state.ws_connected_event,
                self.state.auth_rejected_event,
                self.state.ws_error_event,
                self.state.ws_closed_event,
                timeout=10.0,
            )
        except asyncio.TimeoutError:
            return False, "Timeout waiting for websocket open"

        if idx == 0:
            return True, "Websocket connected successfully!!!"
        elif idx == 1:
            self.state.SSID = None
            return False, "Websocket Token Rejected."
        elif idx == 2:
            return False, self.state.websocket_error_reason or "Websocket error"
        elif idx == 3:
            return False, "Websocket connection closed."
        return False, "Unknown websocket state"

    async def send_ssid(self, timeout=10):
        if not self.state.SSID: return False
        # ===== EVENT-DRIVEN FIX =====
        # ( send_ssid start_websocket )
        if self.state.auth_accepted_event is None:
            self.state.init_events()
        self.state.auth_accepted_event.clear()
        self.state.auth_rejected_event.clear()

        payload = {"session": self.state.SSID, "isDemo": self.account_type, "tournamentId": 0}
        data = f'42["authorization",{json.dumps(payload)}]'
        self.send_websocket_request(data)

        # ===== EVENT-DRIVEN FIX =====
        # polling:
        # while not check_accepted and not check_rejected:
        # if time.time() - start_time > timeout: return False
        # await asyncio.sleep(0.5)
        # accepted rejected .
        try:
            idx = await wait_for_first_event(
                self.state.auth_accepted_event,
                self.state.auth_rejected_event,
                timeout=timeout,
            )
        except asyncio.TimeoutError:
            return False
        return idx == 0  # True accepted, False rejected

    async def connect(self, is_demo):
        self.account_type = 1 if is_demo else 0
        self.state.ssl_Mutual_exclusion = False
        self.state.ssl_Mutual_exclusion_write = False
        check_websocket, websocket_reason = await self.start_websocket()
        if not check_websocket: return check_websocket, websocket_reason
        check_ssid = await self.send_ssid()
        if not check_ssid:
            await self.authenticate()
            if self.state.SSID: await self.send_ssid()
        return check_websocket, websocket_reason

    async def close(self):
        if self.websocket_client and self.websocket_client.wss:
            self.websocket_client.wss.close()
            await asyncio.sleep(1)
        if self.websocket_thread and self.websocket_thread.is_alive():
            self.websocket_thread.join(timeout=5)
        return True

# ==============================================================================
# SECTION 7: QUOTEX STABLE API WITH FULL HISTORY MIXIN
# ==============================================================================
_request_counter = itertools.count(int(time.time() * 1000))



def group_by_period(data, period):
    grouped = defaultdict(list)
    for tick in data:
        timestamp = int(tick[0])
        timeframe = int(timestamp // period)
        grouped[timeframe].append(tick)
    return dict(grouped)



def calculate_candles(history, period):
    if not isinstance(history, list) or not history: return []
    grouped = group_by_period(history, period)
    candles = []
    for minute, ticks in grouped.items():
        open_price = ticks[0][1]
        close_price = ticks[-1][1]
        high_price = max(tick[1] for tick in ticks)
        low_price = min(tick[1] for tick in ticks)
        candle = {'time': minute * period, 'open': open_price, 'close': close_price, 'high': high_price, 'low': low_price, 'ticks': len(ticks)}
        candles.append(candle)
    return candles[:-1] if len(candles) > 1 else candles


# ===== FIX A: =====
# : calculate_candles "tick" [time, price]
# tick[1] open/high/low/close. Quotex
# "history/load" [time, open, close, high, low] (5 ).
# calculate_candles tick :
# open = high = low = close = open_price => !
# fill_gap_once => get_candles => prepare_candles.
# .


# ===== FIX A: =====
# : calculate_candles "tick" [time, price]
# tick[1] open/high/low/close. Quotex
# "history/load" [time, open, close, high, low] (5 ).
# calculate_candles tick :
# open = high = low = close = open_price => !
# fill_gap_once => get_candles => prepare_candles.
# .
def _parse_raw_candles(raw_candles):
    """ WebSocket dicts OHLC .

 "history/load":
 1) [time, open, close, high, low] — Quotex (5 )
 2) [time, open, close, high, low, vol] — volume (6 )
 3) {"time", "open", "high", "low", "close", ...} — dict
 4) [time, price(, volume)] — tick ( )
 """
    if not raw_candles: return []
    parsed = []
    for c in raw_candles:
        try:
            if isinstance(c, dict) and 'time' in c:
                t = int(c.get('time', c.get('timestamp', 0)))
                o = float(c.get('open', 0) or 0)
                h = float(c.get('high', c.get('max', 0)) or 0)
                l = float(c.get('low', c.get('min', 0)) or 0)
                cl = float(c.get('close', c.get('c', 0)) or 0)
                v = int(c.get('volume', c.get('vol', 0)) or 0)
                # v3.0.17 (fix 5, أمر المالك): لا تُرفض شمعة لمجرد قيمة صفر —
                # أصول بأسعار صغيرة قد تحملها بشكل مشروع. الشرط: وقت وclose
                # صحيحان، وأي قيمة صفرية أخرى تُصلَّح من close
                if t > 0 and cl > 0:
                    o = o if o > 0 else cl
                    h = h if h > 0 else max(o, cl)
                    l = l if l > 0 else min(o, cl)
                    parsed.append({'time': t, 'open': o, 'high': h, 'low': l, 'close': cl, 'volume': v})
            elif isinstance(c, (list, tuple)) and len(c) >= 5:
                # Quotex WS: [time, open, close, high, low(, volume)]
                t = int(c[0])
                o = float(c[1])
                cl = float(c[2])
                h = float(c[3])
                l = float(c[4])
                v = int(c[5]) if len(c) >= 6 else 0
                # v3.0.17 (fix 5): نفس سياسة الفرع الأول — وقت وclose صحيحان
                # يكفيان، والأصفار الأخرى تُصلَّح من close
                if t > 0 and cl > 0:
                    o = o if o > 0 else cl
                    h = h if h > 0 else max(o, cl)
                    l = l if l > 0 else min(o, cl)
                    parsed.append({'time': t, 'open': o, 'high': h, 'low': l, 'close': cl, 'volume': v})
            elif isinstance(c, (list, tuple)) and len(c) >= 2:
                # tick format: [time, price(, volume)]
                t = int(c[0])
                p = float(c[1])
                v = int(c[2]) if len(c) >= 3 else 0
                if t > 0 and p > 0:
                    parsed.append({'time': t, 'open': p, 'high': p, 'low': p, 'close': p, 'volume': v})
        except (TypeError, ValueError):
            continue
    return parsed



def process_candles_v2(history, asset, data):
    if not history or not isinstance(history, dict): return data if data else []
    candles_data = history.get(asset, {})
    candles = candles_data.get("candles", [])[1:] if candles_data else []
    combined = candles + (data if data else [])
    if combined:
        candle_dict = {c.get('time'): c for c in combined if isinstance(c, dict) and 'time' in c}
        return list(candle_dict.values()) if candle_dict else []
    return combined



def merge_candles(candles_data):
    if not candles_data: return []
    candle_dict = {c['time']: c for c in candles_data if isinstance(c, dict) and 'time' in c}
    return sorted(candle_dict.values(), key=lambda x: x['time']) if candle_dict else []



class Quotex:
    def __init__(self, email=None, password=None, host="quotex.com", lang="en", proxies=None, user_data_dir="browser", asset_default="EURUSD", period_default=60):
        self.email = email
        self.password = password
        self.host = host
        self.lang = lang
        self.proxies = proxies
        self.user_data_dir = user_data_dir
        self.asset_default = asset_default
        self.period_default = period_default
        self.account_is_demo = 1
        self.codes_asset = {}
        self.api = None
        self.subscribe_candle = []
        self.subscribe_candle_all_size = []
        self.subscribe_mood = []
        session = load_session(self.email, USER_AGENT)
        self.session_data = session

    async def check_connect(self):
        if self.api is None: return False
        # ===== EVENT-DRIVEN FIX =====
        # :
        # await asyncio.sleep(1)
        # return self.api.state.check_accepted_connection == 1
        # . 2s 50ms
        # — latency 1000ms <100ms.
        try:
            await wait_until(
                lambda: self.api.state.check_accepted_connection == 1,
                timeout=2.0,
                poll_interval=0.05,
            )
            return True
        except asyncio.TimeoutError:
            return self.api.state.check_accepted_connection == 1

    async def connect(self):
        self.api = QuotexAPI(self.host, self.email, self.password, self.lang, proxies=self.proxies, user_data_dir=self.user_data_dir)
        self.api.session_data = self.session_data
        self.api.state.SSID = self.session_data.get("token")
        self.api._async_loop = asyncio.get_running_loop()
        if not self.session_data.get("token"):
            check, reason = await self.api.authenticate()
            if not check: return check, reason
        check, reason = await self.api.connect(self.account_is_demo == 1)
        if not check:
            self.session_data = {}
            return False, "Websocket connection rejected."
        return check, reason

    async def change_account(self, balance_mode: str):
        self.account_is_demo = 0 if balance_mode.upper() == "REAL" else 1
        self.api.account_type = self.account_is_demo
        payload = {"demo": self.api.account_type, "tournamentId": 0}
        self.api.send_websocket_request(f'42["account/change",{json.dumps(payload)}]')

    async def get_instruments(self, timeout: float = 12.0):
        if self.api is None:
            return []
        if self.api.instruments:
            return self.api.instruments
        try:
            await self.api.event_registry.clear_event("instruments_ready")
            self.api.send_websocket_request('42["instruments/get"]')
        except Exception:
            return []
        data = await self.api.event_registry.wait_event("instruments_ready", timeout=timeout)
        if isinstance(data, list) and data:
            self.api.instruments = data
        return list(self.api.instruments or [])

    async def get_all_assets(self):
        if self.api is None:
            return {}
        try:
            await self.get_instruments()
        except Exception:
            pass
        for i in (self.api.instruments or []):
            try:
                if isinstance(i, (list, tuple)) and i[0] != "":
                    self.codes_asset[i[1]] = i[0]
            except Exception:
                continue
        return self.codes_asset

    async def start_candles_stream(self, asset="EURUSD", period=60):
        if self.api:
            self.api.current_asset = asset
            self.api.current_period = period
            self.api.subscribe_realtime_candle(asset, period)
            self.api.chart_notification(asset)
            self.api.follow_candle(asset)

    async def get_realtime_candles(self, asset: str):
        if self.api: return self.api.realtime_candles.get(asset, [])
        return []

    async def get_candles(self, asset, end_from_time, offset, period, progressive=False, timeout=30, use_cache=False):
        if self.api is None: return None
        if end_from_time is None: end_from_time = time.time()
        index = calendar.timegm(time.gmtime())
        self.api.candles.candles_data = None
        await self.api.event_registry.clear_event(f'candles_ready_{asset}')
        await self.start_candles_stream(asset, period)
        self.api.get_candles_ws(asset, index, int(end_from_time), offset, period)
        try:
            history_data = await self.api.event_registry.wait_event(f'candles_ready_{asset}', timeout=timeout)
        except Exception:
            return None
        if history_data is None: return None
        candles = self.prepare_candles(asset, period, history_data)
        if progressive: return self.api.historical_candles.get("data", {})
        return candles

    async def _fetch_historical_batch(self, asset, fetch_time, offset, period, index, timeout):
        if self.api is None: return None
        payload = {"asset": asset, "index": index, "time": int(fetch_time), "offset": offset, "period": period}
        ws_msg = f'42["history/load",{json.dumps(payload)}]'
        event_name = f'candles_ready_{asset}_{index}'
        await self.api.event_registry.clear_event(event_name)
        self.api.send_websocket_request(ws_msg)
        try:
            return await self.api.event_registry.wait_event(event_name, timeout=timeout)
        except Exception:
            return None

    def _parse_historical_candles(self, raw_data):
        if raw_data is None: return []
        raw_candles = raw_data.get("data", []) or raw_data.get("candles", [])
        if not raw_candles: return []
        parsed = []
        for c in raw_candles:
            if isinstance(c, list) and len(c) >= 5:
                parsed.append({"time": int(c[0]), "open": float(c[1]), "close": float(c[2]), "high": float(c[3]), "low": float(c[4])})
            elif isinstance(c, dict) and "time" in c:
                parsed.append(c)
        return parsed

    async def get_historical_candles(self, asset, amount_of_seconds, period, timeout=30, max_workers=5, progress_callback=None):
        # ===== FIX 7: (5 workers + chunk=200) =====
        # .
        # (keepalive + watchdog ).
        max_workers = max_workers or 1
        chunk_seconds = period * FETCH_CHUNK_SIZE  # period * 200 = 12000s batch
        all_candles = {}
        current_time = int(time.time())
        target_start_time = current_time - amount_of_seconds
        block_size = amount_of_seconds // max_workers
        semaphore = asyncio.Semaphore(max_workers)
        # v3.0.38 (أمر المالك: «الشموع لا يجب ان تصل الى 100 بالمية لكي ترسل المنصة
        # فقط عندما يصل تحميلها الى 95 بالمية ترسل»): حالة إيقاف مشتركة بين
        # العمال — بمجرد جمع ≥95% من الشموع المتوقعة يوقف كل عامل مشياته فورًا
        # وتُنشر الشموع (الهامش 1.15× يغطي الناقص فالعمق المطلوب كامل).
        try:
            _expected = max(1, int(amount_of_seconds) // max(1, int(period)))
        except Exception:
            _expected = 1
        _send_stop = {"got": 0, "stop": False}

        async def worker(start_t, end_t, worker_id):
            worker_candles = {}
            async with semaphore:
                oldest_t = start_t
                consecutive_failures_in_worker = 0
                while oldest_t > end_t:
                    if _send_stop["stop"]:
                        break               # v3.0.38: وصلنا 95% — أرسل فورًا
                    # ===== FIX 3: batch =====
                    if not self.api or not getattr(self.api.state, 'check_accepted_connection', False):
                        # —
                        break
                    index = next(_request_counter)
                    batch_data = await self._fetch_historical_batch(asset, oldest_t, chunk_seconds, period, index, timeout)
                    if not batch_data:
                        oldest_t -= chunk_seconds
                        consecutive_failures_in_worker += 1
                        if consecutive_failures_in_worker >= 3:
                            # 3 consecutive failures = connection dead — exit
                            break
                        # backoff
                        await asyncio.sleep(FETCH_BATCH_DELAY * 2)
                        continue
                    consecutive_failures_in_worker = 0
                    new_batch = self._parse_historical_candles(batch_data)
                    if not new_batch: oldest_t -= chunk_seconds; continue
                    batch_times = []
                    for c in new_batch:
                        ts = c['time']
                        if ts >= end_t and ts <= start_t:
                            worker_candles[ts] = c
                            batch_times.append(ts)
                    if not batch_times: oldest_t -= chunk_seconds; continue
                    batch_times.sort()
                    _send_stop["got"] += len(batch_times)      # v3.0.38: عدّاد مشترك
                    if (not _send_stop["stop"]) and _send_stop["got"] >= int(_expected * FETCH_SEND_PCT):
                        _send_stop["stop"] = True               # 95% — توقف وانشر
                    new_oldest = batch_times[0]
                    if progress_callback: progress_callback(start_t - new_oldest, start_t - end_t, len(worker_candles), f"Worker-{worker_id}")
                    oldest_t = new_oldest if new_oldest < oldest_t else oldest_t - chunk_seconds
                    # batches (0.1s — )
                    await asyncio.sleep(FETCH_BATCH_DELAY)
            return list(worker_candles.values())

        await self.start_candles_stream(asset, period)
        tasks = []
        for i in range(max_workers):
            s = current_time - (i * block_size)
            e = max(target_start_time, s - block_size)
            tasks.append(worker(s, e, i))
        results = await asyncio.gather(*tasks)
        for batch in results:
            for c in batch: all_candles[c['time']] = c
        return sorted(all_candles.values(), key=lambda x: x['time'])

    def prepare_candles(self, asset, period, history=None):
        if self.api is None: return []
        history_data = history if history is not None else self.api.candles.candles_data
        if history_data is None: return []
        if isinstance(history_data, dict):
            candles_list = history_data.get("candles") or history_data.get("data") or history_data.get("history") or []
        else:
            candles_list = history_data
        if not candles_list: return []
        # ===== FIX A: _parse_raw_candles calculate_candles =====
        # calculate_candles tick [time, price]
        # tick[1] open/high/low/close — (open == high ==
        # low == close) history/load
        # [time, open, close, high, low]. _parse_raw_candles
        # .
        candles_data = _parse_raw_candles(candles_list)
        # grill period ( )
        for c in candles_data:
            c['time'] = (int(c['time']) // period) * period
        # v3.0.17 (fix 3, أمر المالك): رد هذا الطلب فقط. كانت تُدمج مع آخر رد
        # وصل في candle_v2_data (بعد حذف أول شمعة منه [1:]) — وذلك الرد قد
        # يكون من الجلب المتوازي أو الجسر أو سد الفجوات، فيختلط نطاق بآخر
        # وتخرج شموع ناقصة أو من نطاق مختلف
        return merge_candles(candles_data)

    async def close(self):
        if self.api: return await self.api.close()
        return True

# ==============================================================================
# SECTION 8: MT4 WRITER & ASSETS (COMPLETE)
# ==============================================================================
os.environ['SSL_CERT_FILE'] = cert_path
os.environ['WEBSOCKET_CLIENT_CA_BUNDLE'] = cert_path


LOG_FILE = Path("qxchart.log")



def _tf_label(sec):
    """5 -> '5S', 60 -> '1M', 300 -> '5M', 3600 -> '1H'."""
    sec = int(sec)
    if sec < 60: return f"{sec}S"
    if sec % 3600 == 0: return f"{sec // 3600}H"
    return f"{sec // 60}M"



def _tf_seconds_from_label(label):
    """'5S'/'1M'/'5M'/'1H'/... -> seconds (None when unparsable)."""
    s = (label or "").strip().upper()
    if not s: return None
    try:
        if s.endswith("S"): return max(1, int(s[:-1]))
        if s.endswith("M"): return max(1, int(s[:-1])) * 60
        if s.endswith("H"): return max(1, int(s[:-1])) * 3600
        return int(s)
    except Exception:
        return None


def _get_tz_offset() -> int:
    """ (UTC → ). ."""
    if LOCAL_TZ_OFFSET_SECONDS is not None:
        return LOCAL_TZ_OFFSET_SECONDS
    return _SYSTEM_TZ_OFFSET



def _align_time(raw_ts: int, period_seconds: int = None) -> int:
    """Aligns a raw timestamp to period boundary after applying TZ offset.

 period_seconds=None reads PERIOD_SECONDS global dynamically (multi-timeframe support).
 """
    if period_seconds is None:
        period_seconds = PERIOD_SECONDS
    tz = _get_tz_offset()
    return ((int(raw_ts) + tz) // period_seconds) * period_seconds

# Fill missing slots with flat candles. max_gap=1440 (full day) allows filling
# gaps up to 1 day. period_seconds=None reads PERIOD_SECONDS dynamically.



# Fill missing slots with flat candles. max_gap=1440 (full day) allows filling
# gaps up to 1 day. period_seconds=None reads PERIOD_SECONDS dynamically.
def _fill_missing_slots(candles: list, period_seconds: int = None,
                        max_gap: int = 1440) -> list:
    """Fills time gaps between candles with flat candles (previous close).

 - Added candles have volume=0 (marked synthetic).
 - max_gap: max number of periods to fill (1440 = 1 day for M1).
 - period_seconds=None reads PERIOD_SECONDS dynamically (multi-timeframe).
 """
    if period_seconds is None:
        period_seconds = PERIOD_SECONDS
    if len(candles) < 2:
        return list(candles)
    candles = sorted(candles, key=lambda x: x['time'])
    out = [dict(candles[0])]
    for i in range(1, len(candles)):
        prev = out[-1]
        curr = candles[i]
        gap = (curr['time'] - prev['time']) // period_seconds
        if 0 < gap <= max_gap:

            slot = prev['time'] + period_seconds
            while slot < curr['time']:
                out.append({
                    'time': slot,
                    'open': prev['close'],
                    'high': prev['close'],
                    'low': prev['close'],
                    'close': prev['close'],
                    'volume': 0,
                })
                slot += period_seconds
        out.append(dict(curr))
    return out

# Aggregate 1-second candles into target_period (5s, 10s, 15s, 30s) candles.
# Used for sub-60s timeframes: fetch period=1 from server, aggregate locally.



# Aggregate 1-second candles into target_period (5s, 10s, 15s, 30s) candles.
# Used for sub-60s timeframes: fetch period=1 from server, aggregate locally.
def _aggregate_sub_minute(candles: list, target_period: int) -> list:
    """Aggregate 1-second candles into target_period candles.

    For each group of (target_period) consecutive 1s candles:
    - time = first candle's time aligned to target_period boundary
    - open = first candle's open
    - high = max of all highs
    - low = min of all lows
    - close = last candle's close
    - volume = sum of all volumes
    """
    if not candles or target_period <= 1:
        return list(candles)
    candles = sorted(candles, key=lambda x: x['time'])
    buckets = OrderedDict()
    for c in candles:
        bucket_time = (c['time'] // target_period) * target_period
        if bucket_time not in buckets:
            buckets[bucket_time] = {
                'time': bucket_time,
                'open': c['open'],
                'high': c['high'],
                'low': c['low'],
                'close': c['close'],
                'volume': int(c.get('volume', 0) or 0),
            }
        else:
            b = buckets[bucket_time]
            b['high'] = max(b['high'], c['high'])
            b['low'] = min(b['low'], c['low'])
            b['close'] = c['close']
            b['volume'] += int(c.get('volume', 0) or 0)
    return list(buckets.values())

# ===== FIX K: اكتشاف البلد تلقائياً — النطاق حسب الموقع الجغرافي =====
# بنغلاديش (BD) -> market-qx.info ، أي بلد آخر -> quotex.com
DEFAULT_DOMAIN_BANGLADESH = "market-qx.info"
DEFAULT_DOMAIN_GLOBAL = "quotex.com"
QX_HOST = DEFAULT_DOMAIN_GLOBAL
_GEO_CACHE = {"country": None, "checked_at": 0.0}



def detect_country_code(timeout: float = 4.0):
    if _GEO_CACHE["country"] and time.time() - _GEO_CACHE["checked_at"] < 3600:
        return _GEO_CACHE["country"]
    endpoints = [
        ("http://ip-api.com/json/?fields=status,countryCode", lambda d: (d or {}).get("countryCode")),
        ("https://ipapi.co/json/", lambda d: (d or {}).get("country_code")),
        ("https://api.ip.sb/geoip", lambda d: (d or {}).get("country_code")),
    ]
    for url, extract in endpoints:
        try:
            r = requests.get(url, timeout=timeout, headers={"User-Agent": USER_AGENT})
            code = extract(r.json())
            if code:
                _GEO_CACHE["country"] = str(code).upper()
                _GEO_CACHE["checked_at"] = time.time()
                return _GEO_CACHE["country"]
        except Exception:
            continue
    return None


def resolve_qx_host() -> str:
    global QX_HOST
    QX_HOST = DEFAULT_DOMAIN_BANGLADESH if detect_country_code() == "BD" else DEFAULT_DOMAIN_GLOBAL
    return QX_HOST

ASYNC_LOOP = None
ASYNC_ENGINE_GENERATION = 0
_ENGINE_READY = threading.Event()
CONNECTION_ALIVE = False
CLIENT = None
# v3.0.90 (أمر المالك: «المفترض تسجيل الخروج يجب ان يقتل جميع العمليات لكي عند
# تسجيل دخول يضهر كانه جديد»): علم القتل — الخروج يرفعه فتخرج كل حلقات السرفر
# (حلقة الجلب، حلقة الجدول، مستمع الترمنال) من نفسها بنهاية نظيفة، ويُغلق
# الويبسوكت وتُمحى كل مخازن الشموع — فالعودة تكون جلسة أولى كاملة من STAGE 5.
_ENGINE_KILL = threading.Event()
_ENGINE_GEN = 0               # v3.0.90: جيل جلسة السرفر — الخروج يرفع العلم والدخول الجديد يرفع الجيل،
                              # فأي خيط سرفر قديم (جيل أقدم) يخرج حتمًا حتى لو مُسح العلم
EMAIL = None
PASSWORD = None
RECONNECTING = False
ALL_STREAMING_ASSETS = []
LAST_HEALTH_CHECK = 0
HEALTH_CHECK_INTERVAL = 20
# ===== FIX B: =====
# : " ".
# —
# 1000 .
LAST_CONNECTION_DROP_TIME = 0            # 0 =
LONG_DISCONNECT_THRESHOLD = 3600        # 3600s = 1
# ===== FIX F: =====
# mt4_gap_filler print()
# 0.5s →
# . : .
GAP_FILL_SUMMARY = ""  # ( mt4_gap_filler)
_STATUS_MESSAGES_QUEUE = []  # queue for log messages during live table (avoid corrupting redraw)
GAP_FILL_ACTIVE = False  # True


def _log_to_file(line: str):
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f: f.write(line + "\n")
    except Exception: pass

def logmsg(msg: str):
    ts = datetime.now().strftime("%H:%M:%S")
    line = f"[{ts}] {msg}"
    _log_to_file(line)
    print(line, flush=True)

def log_exception(context: str, exc: BaseException):
    logmsg(f"[{context}] {type(exc).__name__}: {exc}")


class Colors:
    GREEN = '\033[92m'; RED = '\033[91m'; BLUE = '\033[94m'; YELLOW = '\033[93m'
    CYAN = '\033[96m'; BOLD = '\033[1m'; DIM = '\033[2m'; RESET = '\033[0m'; CLEAR_LINE = '\033[K'
    WHITE = '\033[97m'; MAGENTA = '\033[95m'; GRAY = '\033[90m'

class _NullHandler(logging.Handler):
    def emit(self, record):
        pass

def suppress_terminal_output():
    """(من m62) يكتم كل مخرجات الطرفية واللوغات داخل كتلة with — لجلب الأصول
    الشامل الذي يطبع آلاف السطور عبر مكتبات خارجية."""
    import contextlib
    _loggers = [logging.getLogger(), logging.getLogger("pyquotex"), logging.getLogger("Quotex"),
                logging.getLogger("websockets"), logging.getLogger("websocket"),
                logging.getLogger("asyncio")]
    _old_levels = [(l, l.level, l.disabled) for l in _loggers]
    _old_handlers = [(l, list(l.handlers)) for l in _loggers]
    for l in _loggers:
        l.handlers = [_NullHandler()]; l.setLevel(logging.CRITICAL + 1); l.disabled = True
    devnull = open(os.devnull, 'w')
    old_stdout, old_stderr = sys.stdout, sys.stderr
    sys.stdout, sys.stderr = devnull, devnull
    try:
        yield
    finally:
        sys.stdout, sys.stderr = old_stdout, old_stderr
        devnull.close()
        for l, lvl, dis in _old_levels: l.setLevel(lvl); l.disabled = dis
        for l, hs in _old_handlers: l.handlers = hs

import contextlib
suppress_terminal_output = contextlib.contextmanager(suppress_terminal_output)



# ===== حالة مخازن الويب/الفريمات (من m62) =====
_WEB_WIPE = {}                  # مفتاح مخزن (صغير الأحرف) → {"tok": str, "ts": float}
_WEB_WIPE_TTL = 180.0           # مهلة الأمان: لو مات الجلب لا يبقى الشارت فارغًا للأبد
_TF_WIPE_OWNER = {}             # (sym, tf_sec) → tok — كاتب مخزن الفريم المصرّح له
prompt_entry = {}               # WEB_BRIDGE: آخر prompt لكل نوع إدخال (بطاقة الدخول)
GOVERNOR = None                 # محافظ الاستقرار — يُركَّب عند التشغيل
MT4_HISTORY_PATH = ""           # نسخة الويب: لا ملفات HST (الشارت هو المخرج الوحيد)

class _MT4WriterStub:
    """(نسخة الويب) نفس واجهة MT4Writer في m62 — بلا كتابة ملفات.
    sync_state يحفظ حالات المزامنة لأن الكود المنقول يقرأها ويكتبها."""
    def __init__(self):
        self.sync_state = {}
        self.enabled = False
    def request_sync(self, *a, **k):
        return False
MT4_WRITER = _MT4WriterStub()

try:
    import psutil
except Exception:
    psutil = None
import shutil as _shutil
shutil = _shutil


# ==============================================================================
# SECTION 10: ASYNC ENGINE + GLOBAL STATE
# ==============================================================================
ASYNC_LOOP = None
ASYNC_ENGINE_GENERATION = 0
_ENGINE_READY = threading.Event()
CONNECTION_ALIVE = False
CLIENT = None
EMAIL = None
PASSWORD = None
RECONNECTING = False
ALL_STREAMING_ASSETS = []
LAST_CONNECTION_DROP_TIME = 0
LONG_DISCONNECT_THRESHOLD = 3600

def _asyncio_loop_exception_handler(loop, context):
    exc = context.get("exception")
    if exc: log_exception(f"asyncio loop (gen {ASYNC_ENGINE_GENERATION})", exc)

def start_async_engine():
    global ASYNC_LOOP, ASYNC_ENGINE_GENERATION, CONNECTION_ALIVE
    while True:
        try:
            ASYNC_ENGINE_GENERATION += 1
            gen = ASYNC_ENGINE_GENERATION
            new_loop = asyncio.new_event_loop()
            new_loop.set_exception_handler(_asyncio_loop_exception_handler)
            asyncio.set_event_loop(new_loop)
            ASYNC_LOOP = new_loop
            _ENGINE_READY.set()
            if gen > 1:
                logmsg(f"[AsyncEngine] event loop recreated (gen {gen}). Rescheduling tasks...")
                CONNECTION_ALIVE = False
                asyncio.run_coroutine_threadsafe(health_monitor(), ASYNC_LOOP)
                asyncio.run_coroutine_threadsafe(auto_reconnect(), ASYNC_LOOP)
                asyncio.run_coroutine_threadsafe(keepalive_loop(), ASYNC_LOOP)
                asyncio.run_coroutine_threadsafe(stale_message_watchdog(), ASYNC_LOOP)
                for asset in ALL_STREAMING_ASSETS:
                    asset.stream_task = None
                    asset.streaming = False
            new_loop.run_forever()
        except Exception as e:
            log_exception(f"AsyncEngine (gen {ASYNC_ENGINE_GENERATION})", e)
            CONNECTION_ALIVE = False
            time.sleep(1)

async_thread = threading.Thread(target=start_async_engine, daemon=True, name="AsyncEngine")
async_thread.start()
_ENGINE_READY.wait(timeout=10)


class Asset:
    @staticmethod
    def _derive_mt4_symbol(raw_symbol: str) -> str:
        s = raw_symbol.strip()
        is_otc = s.upper().endswith("_OTC")
        if is_otc:
            base = s[:-4].upper()
            if PERIOD_SECONDS < 60:
                # Sub-minute: compact name "AUDUSDOTC5S" (11 chars, fits 12-byte header)
                result = f"{base}OTC{SUBSECOND_LABEL}"
            else:
                result = f"{base}-OTC"
        else:
            if PERIOD_SECONDS < 60:
                result = f"{s.upper()}{SUBSECOND_LABEL}"
            else:
                result = s.upper()
        return result[:12] if result else raw_symbol.upper()[:12]

    def __init__(self, symbol):
        self.api_symbol = symbol
        self.symbol = self._derive_mt4_symbol(symbol)
        self.period = PERIOD
        self.price = 0.0
        self.previous_price = 0.0
        # For sub-minute: filename = {symbol}1.hst (e.g., AUDUSD-5S1.hst)
        # symbol is "AUDUSD-5S" (compact, fits 12-byte HST header)
        # For 60s+: filename = {symbol}{PERIOD}.hst (e.g., AUDUSD-OTC5.hst)
        if PERIOD_SECONDS < 60:
            self.path = os.path.join(MT4_HISTORY_PATH, f"{self.symbol}1.hst")
        else:
            self.path = os.path.join(MT4_HISTORY_PATH, f"{self.symbol}{PERIOD}.hst")
        self.candles = []
        self.last_write = 0.0
        self.updates = 0
        self.streaming = False
        self.stream_task = None
        self.last_update_time = 0
        self.last_saved_close = 0.0
        self.last_saved_candle_time = 0
        self.last_saved_candle_count = 0
        self.dirty = False
        self._gap_filled = False

    def digits(self, price: float = None) -> int:
        # FIX J: _resolve_digits ( mt4_digits.json)
        p = price if price is not None else self.price
        return _resolve_digits(self.symbol, p or 0.0)

    def has_new_data(self):
        if not self.candles: return False
        c = self.candles[-1]
        return (c['close'] != self.last_saved_close or c['time'] != self.last_saved_candle_time or len(self.candles) != self.last_saved_candle_count)

    def mark_dirty(self): self.dirty = True

    def write(self, force=False):
        # v9.0: skip HST writing entirely when WRITE_HST_FILES_ENABLED is False.
        # The web dashboard (Flask) is the only output channel.
        if not WRITE_HST_FILES_ENABLED:
            return False
        if not force and not self.has_new_data(): return False
        temp = self.path + ".tmp"
        # For sub-minute timeframes, write period=1 (M1) in the header so MT4 opens it
        header_period = 1 if PERIOD_SECONDS < 60 else self.period
        try:
            with open(temp, 'wb') as f:
                f.write(struct.pack('<i', 400))
                f.write(b"(C)opyright 2003, MetaQuotes Software Corp.".ljust(64, b'\0'))
                f.write(self.symbol.encode('ascii').ljust(12, b'\0')[:12])
                f.write(struct.pack('<i', header_period))
                first_price = self.candles[0]['close'] if self.candles else self.price
                f.write(struct.pack('<i', self.digits(first_price)))
                f.write(struct.pack('<i', int(time.time())))
                f.write(struct.pack('<i', int(time.time())))
                f.write(b'\0' * 52)
                for c in self.candles:
                    f.write(struct.pack('<i', c['time']))
                    f.write(struct.pack('<d', c['open']))
                    f.write(struct.pack('<d', c['low']))
                    f.write(struct.pack('<d', c['high']))
                    f.write(struct.pack('<d', c['close']))
                    f.write(struct.pack('<q', int(c.get('volume', 0))))
            # ===== FIX 4: WinError 5 (Access Denied) + WinError 32 =====
            # WinError 32. WinError 5 (Access Denied)
            # MT4 ( ).
            # : retry WinError 5 + 32 + fallback.
            def _is_lock_error(err_str):
                err_str = err_str.lower()
                return (
                    "winerror 32" in err_str or
                    "used by another process" in err_str or
                    "winerror 5" in err_str or
                    "access denied" in err_str or
                    "accès refusé" in err_str or
                    "acces refusé" in err_str or
                    "permission" in err_str
                )
            replaced = False
            for attempt in range(8):  # 8 5
                try:
                    os.replace(temp, self.path)
                    replaced = True
                    break
                except (PermissionError, OSError) as e:
                    err_str = str(e)
                    if _is_lock_error(err_str):
                        # : 50ms, 100ms, 150ms, 200ms, 250ms...
                        time.sleep(0.05 + 0.05 * attempt)
                        continue
                    raise
            if not replaced:
                # ===== FIX 4: fallback — rename =====
                # os.replace 8 .
                try:
                    with open(self.path, 'wb') as f:
                        # (header + candles)
                        with open(temp, 'rb') as src:
                            f.write(src.read())
                    replaced = True
                except Exception as fallback_err:
                    if not _is_lock_error(str(fallback_err)):
                        logmsg(f"[write:{self.symbol}] fallback write failed: {fallback_err}")
            try:
                if os.path.exists(temp): os.remove(temp)
            except Exception: pass
            if replaced:
                self.last_write = time.time()
                if self.candles:
                    self.last_saved_close = self.candles[-1]['close']
                    self.last_saved_candle_time = self.candles[-1]['time']
                    self.last_saved_candle_count = len(self.candles)
                self.dirty = False
                return True
            return False
        except Exception as e:
            err_str = str(e).lower()
            # ===== FIX 8: WinError 2 (file not found) + WinError 5 + 32 =====
            # — retry .
            if not any(x in err_str for x in [
                'winerror 2', 'winerror 5', 'winerror 32', 'winerror 13',
                'introuvable', 'refusé', 'access', 'permission', 'used by another',
                'ebusy', 'eperm', 'no such file'
            ]):
                logmsg(f"[write:{self.symbol}] write failed: {e}")
            try:
                if os.path.exists(temp): os.remove(temp)
            except Exception: pass
            return False


def _make_progress_printer(symbol: str, start_ts: float, idx: int, total: int):
    display = pretty_asset_name(symbol)
    def on_progress(current, total, label=None, worker_label=None):
        total = total or FETCH_DURATION_SECONDS
        pct = min(current / total, 1.0) if total > 0 else 0
        bar_len = 20
        filled = int(bar_len * pct)
        bar = "#" * filled + "-" * (bar_len - filled)
        elapsed = time.time() - start_ts
        print(f"\r  {display:<25} [{bar}] {pct*100:4.1f}% {elapsed:>2.0f}s", end="", flush=True)
    return on_progress


def _hist_rows(raw, period):
    keys = ("history", "candles", "data") if period == 1 else ("candles", "data", "history")
    for k in keys:
        v = raw.get(k)
        if isinstance(v, list) and v:
            return v
    return []



def _rows_to_points(rows):
    pts = []
    for c in rows:
        try:
            if isinstance(c, dict):
                t = float(c.get('time', c.get('timestamp', 0)))
                if c.get('price') is not None:
                    o = h = l = cl = float(c['price'])
                else:
                    o = float(c.get('open', 0) or 0); h = float(c.get('high', c.get('max', 0)) or 0)
                    l = float(c.get('low', c.get('min', 0)) or 0); cl = float(c.get('close', 0) or 0)
            elif isinstance(c, (list, tuple)) and len(c) >= 5:
                t, o, cl, h, l = float(c[0]), float(c[1]), float(c[2]), float(c[3]), float(c[4])
            elif isinstance(c, (list, tuple)) and len(c) >= 2:
                t = float(c[0]); o = h = l = cl = float(c[1])
            else:
                continue
            if t > 0 and o > 0 and h > 0 and l > 0 and cl > 0:
                pts.append((t, o, h, l, cl))
        except (TypeError, ValueError):
            continue
    return pts



def _bucketize(points, bucket):
    out = OrderedDict()
    for t, o, h, l, c in sorted(points, key=lambda x: x[0]):
        b = int(t) // bucket * bucket
        e = out.get(b)
        if e is None:
            out[b] = {'time': b, 'open': o, 'high': h, 'low': l, 'close': c, 'volume': 1}
        else:
            e['high'] = max(e['high'], h); e['low'] = min(e['low'], l)
            e['close'] = c; e['volume'] += 1
    return list(out.values())



def _subsecond_fetch_timeout() -> int:
    try:
        _span = int(SUBSECOND_HISTORY_SECONDS)
    except Exception:
        _span = 3600
    if _span <= 0:
        _span = 3600
    return max(60, 60 + int(_span / 500) * 2)



async def browser_style_history(api_symbol, period, seconds_back, chunk=None, timeout=15,
                                progress=None, want=None, subscribe=True, end_ts=None):
    if CLIENT is None or CLIENT.api is None:
        return []
    api = CLIENT.api
    if chunk is None:
        chunk = BROWSER_CHUNK_1S if period == 1 else (period * 720 if period < 60 else period * BROWSER_CHUNK_MIN_CANDLES)
    if subscribe and api.current_asset != api_symbol:
        await CLIENT.start_candles_stream(api_symbol, period)
        await asyncio.sleep(0.3)
    end_ts = float(end_ts) if end_ts is not None else time.time()
    target = end_ts - seconds_back
    cursor = end_ts
    step = 0.001 if period == 1 else 1.0
    points, empty, batches, seen_b = [], 0, 0, set()
    _bk = 1 if period == 1 else period
    _t0 = time.time()
    while cursor > target:
        if not getattr(api.state, 'check_accepted_connection', False):
            break
        index = next(_request_counter)
        ev_name = f'candles_ready_{api_symbol}_{index}'
        try:
            raw = await CLIENT._fetch_historical_batch(api_symbol, round(cursor, 3), chunk, period, index, timeout)
        except Exception:
            raw = None
        try:
            await api.event_registry.clear_event(ev_name)
        except Exception:
            pass
        pts = _rows_to_points(_hist_rows(raw, period)) if isinstance(raw, dict) else []
        batches += 1
        if not pts:
            empty += 1
            if empty >= 3:
                break
            cursor -= chunk
            await asyncio.sleep(FETCH_BATCH_DELAY)
            continue
        empty = 0
        points.extend(pts)
        if want:
            seen_b.update(int(p[0]) // _bk for p in pts)
            if len(seen_b) >= want + 2:
                break
        oldest = min(p[0] for p in pts)
        cursor = (oldest - step) if oldest < cursor - step else (cursor - chunk)
        if progress:
            try: progress(min(end_ts - cursor, seconds_back), seconds_back)
            except Exception: pass
        await asyncio.sleep(0.05)
    points = [p for p in points if p[0] >= target]
    logmsg(f"[hist:{api_symbol}] done: {len(points)} points in {time.time()-_t0:.1f}s ({batches} batches)")
    return _bucketize(points, 1 if period == 1 else period)


async def _parallel_tf_history(api_symbol, period, seconds_back, timeout=30,
                               max_workers=None, end_ts=None, allow_sub_minute=False):
    """v3.0.26 (أمر المالك: «طريقة تحميل فريم 5 دقائق وفريم 10 وفريم 15 وفريم
    30 وفريم 1 ساعة يجب ان يكون مثل فريم 1 دقيقة … من المفترض 4 ثواني مثل
    فريم 1 دقيقة»): طريقة فريم 1 دقيقة نفسها للفريمات من 1m فما فوق.

    فريم 1m يحمل تاريخه عند الإقلاع بـ CLIENT.get_historical_candles —
    5 عمال متوازيين (FETCH_MAX_WORKERS)، كل عامل يمشي على كتلة زمنية خاصة
    به بدفعات period×FETCH_CHUNK_SIZE عبر طلب history/load المستقل
    (_fetch_historical_batch — حدث candles_ready_{asset}_{index} فريد لكل
    دفعة فلا تتداخل الردود)، بنفس الإيقاع (FETCH_BATCH_DELAY بين الدفعات)
    وبنفس التراجع عند الدفعات الفارغة (سكون ×2 وخروج بعد 3 فشل متتالٍ)
    وبنفس إزالة التكرار بالزمن. هذه النسخة تعيد إنتاج الآلية نفسها حرفيًا
    لفريمات الخلفية (period ≥ 60) بلا استثناء واحد في السلوك.

    الفرق الوحيد عمدًا — لا start_candles_stream إطلاقًا: داخلها
    subscribe_realtime_candle يرسل instruments/update بفريم الفريم الزمني
    ويمسح realtime_candles[asset] فتقلب مجرى الحي للعملة المفتوحة إلى
    فريم التاريخي (نفس سبب subscribe=False في browser_style_history).
    طلب history/load نفسه مستقل عن الاشتراك تمامًا — فالجلب الموازي آمن
    على البث الحي والجسر 1s→1m لا يتأثر إطلاقًا.

    الشكل الناتج نفس شكل browser_style_history حرفيًا:
    [{time, open, high, low, close, volume}] مرتبة زمنيًا (طوابع المنصة
    الخام — المحاذاة وإزالة التكرار والدمج مع الحي تبقى في _load_tf_history
    كما هي دون أي تغيير). 5S لا تمر من هنا أبدًا — طريقتها الخاصة كما هي.
    v3.0.61: استثناء وحيد بطلب صريح — allow_sub_minute=True لطلبات الأيام الصريحة
    فقط (بطاقة الإعدادات برمز قيد المحو / بطاقة أيام صفحة الشارت): نفس دفعات
    period×200 ونفس العمال والإيقاع والتراجع حرفيًا لأن الحلقة كلها مستقلة عن
    الفريم، والتحميلات الافتراضية لفريمات الثواني تبقى بطريقتها الخاصة كما هي."""
    if CLIENT is None or CLIENT.api is None:
        return []
    period = int(period)
    # v3.0.61: القيد الأصلي يبقى لكل المتصلين القدامى كما هو حرفيًا — فريمات الثواني
    # لا تدخل هنا إلا بطلب أيام صريح (allow_sub_minute=True من _load_tf_history
    # حصرًا)، لأن الحلقة نفسها مستقلة عن الفريم (دفعات period×200، نفس العمال
    # والإيقاع والتراجع وقاعدة 95%) فلا يتغير سلوك 1m+ ولا طريقة 5S الخاصة إطلاقًا.
    if period < 60 and not allow_sub_minute:
        return []                    # 5S بطريقتها الخاصة — هذا المسار ليس لها
    seconds_back = max(60, int(seconds_back))
    api = CLIENT.api
    max_workers = int(max_workers or FETCH_MAX_WORKERS) or 1
    chunk_seconds = period * FETCH_CHUNK_SIZE        # نفس دفعة فريم 1m حرفيًا
    now = int(end_ts) if end_ts is not None else int(time.time())
    target_start_time = now - seconds_back
    block_size = max(chunk_seconds, seconds_back // max_workers)
    semaphore = asyncio.Semaphore(max_workers)
    _t0 = time.time()
    batches = 0
    # v3.0.38 (أمر المالك: «الشموع لا يجب ان تصل الى 100 بالمية لكي ترسل المنصة
    # فقط عندما يصل تحميلها الى 95 بالمية ترسل»): حالة إيقاف مشتركة — بمجرد
    # جمع ≥95% من الشموع المتوقعة يوقف كل عامل مشياته فورًا وتُنشر الشموع
    # (الهامش 1.15× في معادلة الأيام يغطي الناقص فالعمق المطلوب كامل).
    try:
        _expected = max(1, seconds_back // max(1, period))
    except Exception:
        _expected = 1
    _send_stop = {"got": 0, "stop": False}

    async def _worker(start_t, end_t, worker_id):
        nonlocal batches
        worker_pts = []
        oldest_t = start_t
        consecutive_failures = 0
        async with semaphore:
            while oldest_t > end_t:
                if _send_stop["stop"]:
                    break                # v3.0.38: وصلنا 95% — أرسل فورًا
                if not getattr(api.state, 'check_accepted_connection', False):
                    break
                index = next(_request_counter)
                batch_data = await CLIENT._fetch_historical_batch(
                    api_symbol, oldest_t, chunk_seconds, period, index, timeout)
                batches += 1
                if not batch_data:
                    oldest_t -= chunk_seconds
                    consecutive_failures += 1
                    if consecutive_failures >= 3:
                        break            # نفس خروج فريم 1m: الاتصال ميت
                    await asyncio.sleep(FETCH_BATCH_DELAY * 2)   # نفس التراجع
                    continue
                consecutive_failures = 0
                new_batch = CLIENT._parse_historical_candles(batch_data)
                if not new_batch:
                    oldest_t -= chunk_seconds
                    continue
                batch_times = []
                for c in new_batch:
                    ts = int(c.get('time', 0))
                    if ts >= end_t and ts <= start_t:
                        o = float(c.get('open', 0) or 0)
                        h = float(c.get('high', 0) or 0)
                        l = float(c.get('low', 0) or 0)
                        cl = float(c.get('close', 0) or 0)
                        if ts > 0 and o > 0 and h > 0 and l > 0 and cl > 0:
                            worker_pts.append((ts, o, h, l, cl))
                            batch_times.append(ts)
                if not batch_times:
                    oldest_t -= chunk_seconds
                    continue
                batch_times.sort()
                _send_stop["got"] += len(batch_times)        # v3.0.38: عدّاد مشترك
                if (not _send_stop["stop"]) and _send_stop["got"] >= int(_expected * FETCH_SEND_PCT):
                    _send_stop["stop"] = True                 # 95% — توقف وانشر
                new_oldest = batch_times[0]
                oldest_t = new_oldest if new_oldest < oldest_t else oldest_t - chunk_seconds
                await asyncio.sleep(FETCH_BATCH_DELAY)   # نفس إيقاع فريم 1m
        return worker_pts

    tasks = []
    for i in range(max_workers):
        s = now - (i * block_size)
        e = max(target_start_time, s - block_size)
        tasks.append(_worker(s, e, i))
    results = await asyncio.gather(*tasks)
    pts = [p for blk in results for p in blk]
    pts = [p for p in pts if p[0] >= target_start_time]
    out = _bucketize(pts, period)
    logmsg(f"[hist:{api_symbol}:{_tf_label(period)}] parallel fetch (1m method): "
           f"{len(out)} candles in {time.time()-_t0:.1f}s ({batches} batches, "
           f"{max_workers} workers)")
    return out


async def fetch_candles_once(asset: Asset, idx=1, total=1):
    api_name = asset.api_symbol
    display_name = asset.symbol
    candles = []
    # Sub-minute timeframes: fetch period=1 (1s candles) then aggregate locally
    is_sub_minute = PERIOD_SECONDS < 60
    fetch_period = 1 if is_sub_minute else PERIOD_SECONDS
    if is_sub_minute:
        # Use get_candles (single request) — more reliable for period=1
        # Make staggered requests going backwards in time
        try:
            on_progress = _make_progress_printer(display_name, time.time(), idx, total)
            try: on_progress(FETCH_DURATION_SECONDS, FETCH_DURATION_SECONDS)
            except Exception: pass
            # الهدف: نحاول جلب ما يكفي لـ INITIAL_CANDLES شموع مجمّعة
            # INITIAL_CANDLES * PERIOD_SECONDS = عدد شموع 1s المطلوبة
            # هامش 1.5x (بدل 2x) لتقليل وقت الجلب وبالتالي تقليل الفجوة الزمنية
            # الفجوة الكبيرة = شموع مفقودة أكثر بين التاريخي والبث المباشر
            target_1s_count = int(INITIAL_CANDLES * PERIOD_SECONDS * 1.5)
            chunk_seconds = 500  # ~500 1s candles per request (server limit)
            all_candles_1s = []
            current_end = time.time()
            # زيادة max_chunks من 20 → 40 لضمان جلب كافٍ حتى للأصول البطيئة
            max_chunks = 40
            chunks_done = 0
            # تتبع الـ chunks الفارغة المتتالية (للإيقاف المبكر الذكي)
            empty_chunks_in_a_row = 0
            while len(all_candles_1s) < target_1s_count and chunks_done < max_chunks:
                chunk_end = current_end - (chunks_done * chunk_seconds)
                try:
                    res_chunk = await asyncio.wait_for(
                        CLIENT.get_candles(api_name, chunk_end, chunk_seconds, fetch_period),
                        timeout=20,
                    )
                except Exception as e:
                    if chunks_done == 0:
                        logmsg(f"[fetch:{display_name}] get_candles(period=1) chunk {chunks_done+1} failed: {e}")
                    # retry once on transient error
                    if empty_chunks_in_a_row < 2:
                        empty_chunks_in_a_row += 1
                        await asyncio.sleep(0.2)
                        continue
                    break
                if not res_chunk or len(res_chunk) == 0:
                    empty_chunks_in_a_row += 1
                    # 3 chunks فارغة متتالية = نهاية التاريخ المتاح → توقف
                    if empty_chunks_in_a_row >= 3:
                        break
                    chunks_done += 1
                    continue
                # عتبة إيقاف أقل صرامة (من 50 → 10): بعض الأصول تُرجع 20-30 شمعة فقط في نهاية الأسبوع
                # هذا طبيعي ولا يعني أننا وصلنا لنهاية التاريخ
                if len(res_chunk) < 10 and chunks_done > 0:
                    all_candles_1s.extend(res_chunk)
                    break
                empty_chunks_in_a_row = 0
                all_candles_1s.extend(res_chunk)
                chunks_done += 1
                try:
                    pct = min(len(all_candles_1s) / target_1s_count, 1.0)
                    on_progress(pct * FETCH_DURATION_SECONDS, FETCH_DURATION_SECONDS)
                except Exception:
                    pass
                # delay صغير (0.03 بدل 0.05) لتسريع الجلب
                await asyncio.sleep(0.03)
            # De-duplicate by time
            seen_ts = set()
            unique_1s = []
            for c in all_candles_1s:
                if isinstance(c, dict):
                    ts = int(float(c.get('time', c.get('timestamp', 0))))
                    if ts not in seen_ts:
                        seen_ts.add(ts)
                        unique_1s.append(c)
            candles = unique_1s
            # No log message here — fetch_candles_with_retry prints the final count
        except Exception as e:
            print()
            logmsg(f"[fetch:{display_name}] get_candles(period=1) failed: {e}")
    else:
        # 60s+ timeframe — use parallel get_historical_candles
        if hasattr(CLIENT, 'get_historical_candles'):
            # v3.0.53 (موافقة المالك: «نعم طبق تلك التعديلات» بعد تشخيص فشل الجلب):
            # سقف 60 ثانية الثابت كان يُلغي جلبًا سليمًا لكنه بطيء ويرمي كل ما جُمع
            # (السجل: 38.5% عند 33s ⇒ يحتاج ~86s ⇒ «failed:» برسالة فارغة لأن نص
            # asyncio.TimeoutError فارغ). المهلة صارت مرنة كالكود الناجح: تتمدد مع
            # حجم التاريخ المطلوب — 120 ثانية لكل يوم بحد أدنى 120 ثانية.
            _hist_timeout = max(120, int(HISTORY_DAYS * 60 * 2))
            try:
                on_progress = _make_progress_printer(display_name, time.time(), idx, total)
                res = await asyncio.wait_for(
                    CLIENT.get_historical_candles(
                        api_name,
                        amount_of_seconds=FETCH_DURATION_SECONDS,
                        period=PERIOD_SECONDS,
                        max_workers=FETCH_MAX_WORKERS,
                        progress_callback=on_progress
                    ),
                    timeout=_hist_timeout,
                )
                if res and len(res) > 0: candles = res
            except asyncio.TimeoutError:
                print()
                logmsg(f"[fetch:{display_name}] get_historical_candles timed out after {_hist_timeout}s")
            except Exception as e:
                print()
                logmsg(f"[fetch:{display_name}] get_historical_candles failed: {e}")
    if candles:
        formatted = []
        for c in candles:
            if not isinstance(c, dict): continue
            try:
                ts = int(float(c.get("time", c.get("timestamp", 0))))
                # Align to fetch_period (1s for sub-minute, PERIOD_SECONDS otherwise)
                aligned = _align_time(ts, period_seconds=fetch_period)
                o, h, l, cl = float(c.get("open", 0)), float(c.get("high", c.get("max", 0))), float(c.get("low", c.get("min", 0))), float(c.get("close", 0))
                if o > 0 and h > 0 and l > 0 and cl > 0:
                    # v3.0.17 (fix 5, أمر المالك): الحجم العشوائي المزيف
                    # (randint بين 50 و200) كان يُختم على كل شمعة تاريخية —
                    # مضلل إن استُعمل في أي منطق. الحجم الحقيقي إن وفره
                    # السيرفر، وإلا صفر
                    formatted.append({'time': aligned, 'open': o, 'high': h, 'low': l, 'close': cl,
                                      'volume': int(c.get("volume", c.get("vol", 0)) or 0)})
            except Exception: continue
        # Aggregate 1s candles into target subsecond timeframe
        if is_sub_minute and formatted:
            formatted = _aggregate_sub_minute(formatted, PERIOD_SECONDS)
        seen, unique = set(), []
        for c in formatted:
            if c['time'] not in seen:
                seen.add(c['time'])
                unique.append(c)
        unique.sort(key=lambda x: x['time'])
        return unique[-INITIAL_CANDLES:]
    return []


# ==============================================================================
# ===== WEB_BRIDGE FETCH HELPER (سد فجوة الشموع الأخيرة بين التاريخي والبث) =====
# ==============================================================================
# هذه الدالة المستقلة تُحاكي أسلوب كود 199 الشموع الذي يعمل بدون ثغرات:
#   1) طلب واحد (وليس متوازي) عبر CLIENT.get_candles
#   2) ينتهي عند time.time() الحالي (وليس T0 عند بداية الجلب التاريخي)
#   3) يستقبل آخر BRIDGE_FETCH_CANDLES شموع بما فيها الشمعة الحالية المتشكلة
#   4) يدمجها مع الشموع التاريخية (الشمعة الجسرية تستبدل التاريخية في نفس الفترة)
#
# الأمان:
#   - إذا فشلت لأي سبب، تُرجع existing_candles كما هي دون أي تغيير
#   - لا تُكسر أبداً سير عمل fetch_candles_with_retry
#   - تُحترم BRIDGE_FETCH_ENABLED=False (يمكن تعطيلها فوراً)
#   - تستخدم Semaphore لمنع إرهاق الخادم بطلبات متزامنة
# ==============================================================================


# ==============================================================================
# ===== WEB_BRIDGE FETCH HELPER (سد فجوة الشموع الأخيرة بين التاريخي والبث) =====
# ==============================================================================
# هذه الدالة المستقلة تُحاكي أسلوب كود 199 الشموع الذي يعمل بدون ثغرات:
#   1) طلب واحد (وليس متوازي) عبر CLIENT.get_candles
#   2) ينتهي عند time.time() الحالي (وليس T0 عند بداية الجلب التاريخي)
#   3) يستقبل آخر BRIDGE_FETCH_CANDLES شموع بما فيها الشمعة الحالية المتشكلة
#   4) يدمجها مع الشموع التاريخية (الشمعة الجسرية تستبدل التاريخية في نفس الفترة)
#
# الأمان:
#   - إذا فشلت لأي سبب، تُرجع existing_candles كما هي دون أي تغيير
#   - لا تُكسر أبداً سير عمل fetch_candles_with_retry
#   - تُحترم BRIDGE_FETCH_ENABLED=False (يمكن تعطيلها فوراً)
#   - تستخدم Semaphore لمنع إرهاق الخادم بطلبات متزامنة
# ==============================================================================
def _merge_live_and_server(live, server, period_secs=None):
    """v3.0.17 (fix 1, أمر المالك): دمج لا يُرجع الشمعة الحية للخلف.

    المشكلة: الجلب الدوري (web_candle_refresher كل 30 ثانية + الجلب الأولي)
    كان يدمج هكذا: أي شمعة حية تحمل وقت آخر شمعة سيرفر تُهمل وتبقى نسخة
    السيرفر — وهي لقطة صُوِّرت لحظة الطلب، فتعود close/high/low للخلف ويختفي
    جزء من الشمعة المتشكلة أمام العين.

    العقد (v3.0.23 — أمر المالك: «open من الحية بدل السيرفر للشمعتين الأخيرتين»):
      • الشمعتان الأخيرتان في القائمة الحية (المتشكلة + المغلقة للتو) أو أي شمعة
        متشكلة (t >= بداية نافذة الآن): open/close من الحية — دمج
        web_candle_refresher كل 30 ثانية كان الكاتب الوحيد الذي يبدّل open
        لشمعة قائمة بلقطة السيرفر فتقفز الشمعة في منتصف حياتها؛ الآن ما يراه
        المستخدم لا يتغير أبدًا.
      • high/low أوسع المدىين دائمًا.
      • الشموع الأقدم من الأخيرتين: السيرفر مرجعي لكن لا نُضيّق المدى بالحواف
        الحية.
      • لا await بين نسخ القائمة والإسناد — العملية ذرية.
    """
    period_secs = period_secs or PERIOD_SECONDS
    cur = _align_time(int(time.time()), period_secs)
    m = {c['time']: dict(c) for c in server}
    # v3.0.23 (5، أمر المالك): الأخيرتان في القائمة الحية — open/close منهما من
    # الحية بدل السيرفر (منع تبدّل open كل 30 ثانية)، وhigh/low أوسع المدىين.
    _lt = sorted(c['time'] for c in live)
    _last2 = set(_lt[-2:]) if len(_lt) >= 2 else set(_lt)
    for c in live:
        t, s = c['time'], m.get(c['time'])
        if s is None:
            m[t] = dict(c)
        elif t >= cur or t in _last2:   # المتشكلة + الأخيرتان: open/close من الحية
            m[t] = {'time': t, 'open': c['open'],
                    'high': max(s['high'], c['high']),
                    'low':  min(s['low'],  c['low']),
                    'close': c['close'], 'volume': c.get('volume', 0)}
        else:            # مغلقة أقدم من الأخيرتين: السيرفر مرجعي لكن لا نُضيّق المدى
            s['high'] = max(s['high'], c['high'])
            s['low']  = min(s['low'],  c['low'])
    return [m[k] for k in sorted(m)]


async def fetch_candles_with_retry(asset: Asset, max_retries=3, idx=1, total=1):
    # For sub-minute, use lower threshold + 1 retry (server caps ~500-1000 1s candles)
    is_sub_minute = PERIOD_SECONDS < 60
    threshold = 20 if is_sub_minute else MIN_CANDLES_THRESHOLD
    max_retries = 1 if is_sub_minute else MAX_FETCH_RETRIES
    last_error = None
    for attempt in range(1, max_retries + 1):

        if not CONNECTION_ALIVE or CLIENT is None or CLIENT.api is None:
            logmsg(f"[fetch_retry:{asset.symbol}] connection dead before attempt {attempt}; waiting for reconnect...")
            # (timeout 15s)
            try:
                await wait_until(
                    lambda: CONNECTION_ALIVE and CLIENT is not None and CLIENT.api is not None,
                    timeout=15.0,
                    poll_interval=0.5,
                )
            except asyncio.TimeoutError:
                logmsg(f"[fetch_retry:{asset.symbol}] reconnect did not happen within 15s; giving up on this asset")
                return 0, attempt
        try:
            candles = await fetch_candles_once(asset, idx, total)
        except Exception as e:
            candles = []
            last_error = e
            logmsg(f"[fetch_retry:{asset.symbol}] attempt {attempt}/{max_retries} raised: {e}")
        # ===== WEB_BRIDGE FETCH: سد فجوة 4-5 شموع بين التاريخي والبث المباشر =====
        # استدعاء آمن: أي خطأ يُرجع candles كما هي دون كسر العملية.
        # يُجرّب آخر BRIDGE_FETCH_CANDLES شمعة تنتهي عند time.time() الحالي.
        if candles and len(candles) > 0:
            try:
                candles = await _bridge_fetch_recent_candles(asset, candles)
            except Exception as bridge_err:
                # الأمان التام: لا تُكسر الجلب التاريخي أبداً
                logmsg(f"[fetch_retry:{asset.symbol}] bridge skipped (non-fatal): {bridge_err}")
        if len(candles) >= threshold:
            # v3.0.17 (fix 1, أمر المالك): دمج لا يُرجع الشمعة الحية للخلف —
            # كانت نسخة السيرفر (لقطة لحظة الطلب) تستبدل الشمعة الحية فيعود
            # close/high/low للخلف مع كل دورة تحديث كل 30 ثانية
            asset.candles = _merge_live_and_server(list(asset.candles or []), candles, PERIOD_SECONDS)
            if asset.candles: asset.price = asset.candles[-1]['close']
            asset.write(force=True)
            # Update MT4_WRITER.sync_state with the full historical + live candles
            # so update_candle doesn't overwrite HST with only the few live candles
            MT4_WRITER.sync_state[asset.symbol] = {
                'period': PERIOD,
                'candles': list(asset.candles),
                'last_write': 0,
                'last_price': float(asset.candles[-1]['close']) if asset.candles else 0.0,
            }
            return len(asset.candles), attempt

        # Merge even for low counts — نفس دالة الدمج الآمن (fix 1)
        asset.candles = _merge_live_and_server(list(asset.candles or []), candles, PERIOD_SECONDS)
        if asset.candles: asset.price = asset.candles[-1]['close']
        asset.write(force=True)
        # Update sync_state even for low counts
        if asset.candles:
            MT4_WRITER.sync_state[asset.symbol] = {
                'period': PERIOD,
                'candles': list(asset.candles),
                'last_write': 0,
                'last_price': float(asset.candles[-1]['close']) if asset.candles else 0.0,
            }
        # ===== FIX 3: exponential backoff retries =====
        if attempt < max_retries:
            delay = min(RETRY_BACKOFF_BASE * (2 ** (attempt - 1)), RETRY_BACKOFF_MAX)
            logmsg(f"[fetch_retry:{asset.symbol}] attempt {attempt}/{max_retries} got {len(candles)} candles; retry in {delay:.1f}s")
            await asyncio.sleep(delay)
    if last_error:
        logmsg(f"[fetch_retry:{asset.symbol}] all {max_retries} attempts failed. Last error: {last_error}")
    return len(candles), max_retries


# ==============================================================================
# SUBSECOND STREAM — separate system for 5s/10s/15s/30s timeframes
# Does NOT use fetch_candles_with_retry, MT4_WRITER.update_candle, or mt4_gap_filler.
# Aggregates realtime ticks into subsecond candles and writes HST directly.
# ==============================================================================



def _subsecond_write_hst(asset_symbol: str, candles: list):
    """Write subsecond HST file. Period field = 1 (MT4 minimum).
    Filename: {asset_symbol}1.hst (e.g., AUDUSD-5S-OTC1.hst)
    """
    if not candles:
        return
    file_name = f"{asset_symbol}1.hst"
    file_path = os.path.join(MT4_HISTORY_PATH, file_name)
    temp_path = file_path + '.tmp'
    try:
        os.makedirs(MT4_HISTORY_PATH, exist_ok=True)
    except Exception:
        pass
    try:
        header = bytearray(148)
        struct.pack_into('<I', header, 0, 400)
        struct.pack_into('64s', header, 4, b'MetaQuotes Software Corp.'.ljust(64, b'\x00'))
        struct.pack_into('12s', header, 68, asset_symbol[:12].encode('ascii').ljust(12, b'\x00'))
        struct.pack_into('<I', header, 80, 1)  # period = 1 (M1, MT4 minimum)
        first_price = candles[0]['close'] if candles else 0.0
        digits = _resolve_digits(asset_symbol, first_price)
        struct.pack_into('<I', header, 84, digits)
        struct.pack_into('<I', header, 88, 0)
        struct.pack_into('<I', header, 92, 0)
        body_size = len(candles) * 44
        buffer = bytearray(148 + body_size)
        buffer[:148] = header
        offset = 148
        for c in candles:
            struct.pack_into('<I', buffer, offset, int(c['time']))
            struct.pack_into('<d', buffer, offset + 4, float(c['open']))
            struct.pack_into('<d', buffer, offset + 12, float(c['low']))
            struct.pack_into('<d', buffer, offset + 20, float(c['high']))
            struct.pack_into('<d', buffer, offset + 28, float(c['close']))
            struct.pack_into('<Q', buffer, offset + 36, int(c.get('volume', 0)))
            offset += 44
        with open(temp_path, 'wb') as f:
            f.write(buffer)
        # atomic replace with retry
        replaced = False
        for attempt in range(5):
            try:
                os.replace(temp_path, file_path)
                replaced = True
                break
            except (PermissionError, OSError):
                time.sleep(0.05)
                continue
        if not replaced:
            try:
                with open(file_path, 'wb') as f:
                    f.write(buffer)
            except Exception:
                pass
    except Exception:
        pass
    finally:
        if os.path.exists(temp_path):
            try: os.remove(temp_path)
            except Exception: pass


async def fetch_subsecond_history(asset: Asset, idx: int = 1, total: int = 1,
                                  subsecond_seconds: int = None, target_candles: int = None, label: str = None):
    if CLIENT is None or CLIENT.api is None:
        return []
    _sec = subsecond_seconds if subsecond_seconds is not None else SUBSECOND_SECONDS
    _target = target_candles if target_candles is not None else SUBSECOND_HISTORY_CANDLES
    _label = label if label is not None else (SUBSECOND_LABEL or f"{_sec}S")
    if not _sec or _sec <= 0:
        return []
    try:
        if subsecond_seconds is None and target_candles is None and not label:
            _res = await _subsecond_history_browser(asset)
            if _res:
                return _res
        else:
            secs_back = int(_target * _sec * 1.05)
            one = await browser_style_history(asset.api_symbol, _sec, secs_back, subscribe=False)
            if one:
                tz = _get_tz_offset()
                for c in one:
                    c['time'] += tz
                return one[-_target:]
            if _sec > 1:
                one_1s = await browser_style_history(asset.api_symbol, 1, secs_back, subscribe=False)
                if one_1s:
                    tz = _get_tz_offset()
                    for c in one_1s:
                        c['time'] += tz
                    agg = _aggregate_sub_minute(one_1s, _sec)
                    if agg:
                        return agg[-_target:]
        logmsg(f"[subfetch:{asset.symbol}] returned nothing")
    except Exception as e:
        logmsg(f"[subfetch:{asset.symbol}] failed: {e}")
    return []



async def _subsecond_history_browser(asset):
    secs_back = int(SUBSECOND_HISTORY_CANDLES * SUBSECOND_SECONDS * 1.05)
    try:
        native = await browser_style_history(asset.api_symbol, SUBSECOND_SECONDS, secs_back)
    except Exception as e:
        logmsg(f"[subfetch:{asset.symbol}] native failed: {e}")
        native = []
    if native:
        tz = _get_tz_offset()
        for c in native:
            c['time'] += tz
        return native[-SUBSECOND_HISTORY_CANDLES:]
    one_s = await browser_style_history(asset.api_symbol, 1, secs_back)
    if not one_s:
        return []
    tz = _get_tz_offset()
    for c in one_s:
        c['time'] += tz
    return _aggregate_sub_minute(one_s, SUBSECOND_SECONDS)[-SUBSECOND_HISTORY_CANDLES:]



async def fetch_1s_and_aggregate_to_1m(asset: Asset, idx: int = 1, total: int = 1) -> list:
    """v8.6: Fetch 1-second candles and aggregate them to 1-minute candles.

    This is used as the most granular bridge for M1 mode -- the resulting 1m candles
    fill the gap between the historical 1m fetch's last candle and the live stream's
    current candle. Because each 1m candle is built from 60 consecutive 1s candles,
    there are NO gaps in the aggregated 1m candle (assuming the server's 1s data is
    continuous, which it is for popular OTC pairs).

    Args:
        asset: the Asset to fetch 1s candles for
        idx, total: progress info for logging

    Returns:
        (candles_1m, n_1s) -- the aggregated 1m candles and the raw 1s source count
    """
    # v8.5: return (candles_1m, n_1s) tuple so the caller can print the 1s
    # source count in the console before the historical fetch begins.
    if not M1_USE_1S_BRIDGE:
        return [], 0
    _fetch_start = time.time()
    try:
        candles_1s = await asyncio.wait_for(
            fetch_subsecond_history(
                asset,
                idx=idx,
                total=total,
                subsecond_seconds=1,
                target_candles=M1_1S_BRIDGE_TARGET,
                label="1S",
            ),
            timeout=M1_BRIDGE_TIMEOUT,
        )
    except asyncio.TimeoutError:
        logmsg(f"[1s_bridge:{asset.symbol}] 1s fetch timeout after {M1_BRIDGE_TIMEOUT}s")
        return [], 0
    except Exception as e:
        logmsg(f"[1s_bridge:{asset.symbol}] 1s fetch failed: {e}")
        return [], 0
    if not candles_1s:
        logmsg(f"[1s_bridge:{asset.symbol}] 1s returned 0 candles")
        return [], 0
    # Aggregate 1s -> 1m (every 60 consecutive 1s candles = 1 1m candle).
    # This is the most granular aggregation -- if the 1s data is continuous,
    # the resulting 1m candle has NO gaps (the user's explicit request).
    candles_1m = _aggregate_sub_minute(candles_1s, 60)
    _fetch_elapsed = time.time() - _fetch_start
    # v8.5/v8.6: print a clear console line showing the 1s fetch happened --
    # the user explicitly asked "must print the loading of those candles before
    # loading 1-minute candles". Use 'print' (not logmsg) so it shows on the
    # console, not just the verbose log. This print fires BEFORE the historical
    # 1m fetch begins.
    _display = pretty_asset_name(asset.symbol)
    print(
        f"\r{Colors.CLEAR_LINE}  {Colors.CYAN}{_display:<25}{Colors.RESET} "
        f"{Colors.DIM}fetched {len(candles_1s)} 1s candles in {_fetch_elapsed:.1f}s "
        f"-> {len(candles_1m)} 1m bridge{Colors.RESET}"
    )
    logmsg(
        f"[1s_bridge:{asset.symbol}] {len(candles_1s)} 1s -> {len(candles_1m)} 1m bridge candles"
    )
    return candles_1m, len(candles_1s)


async def _m1_bridge_and_history_parallel(asset: Asset, idx: int = 1, total: int = 1, on_hist=None):
    """v11.0: Run the 1s->1m bridge fetch and the historical 1m fetch CONCURRENTLY.

    v3.0.42 (أمر المالك: «يجب ان يكون كل شيئ سريع»): on_hist — callback يُستدعى
    لحظة اكتمال الجلب التاريخي وقبل انتظار جسر 1s ليُدفع المالك للشارت فورًا
    (الجسر سد فجوة آخر ~6 شموع فقط ولا يبرر انتظار المالك حتى مهلته 30 ثانية).

    User question: "هل قللت من تسريع عملية سحب الشموع؟ أراها ~8 ثوانٍ والمفروض 4".
    Root cause of the 8s: the two fetches were strictly sequential
    (bridge 1-2s + sleep(1.0s) + historical 2-4s). They are independent
    history/load requests and every response is keyed by its own request
    index (candles_ready_{asset}_{index}), so running them in parallel is safe.
    Peak in-flight requests: 5 historical workers + 1 bridge batch = 6
    (well below the 10-workers level that used to drop the connection).

    Returns:
        (bridge_1m_candles, n_1s, candles_count, attempts)
        - bridge_1m_candles/n_1s: the aggregated 1m bridge (may be [] on failure)
        - candles_count/attempts: result of fetch_candles_with_retry
    """
    display = pretty_asset_name(asset.symbol)
    _t0 = time.time()
    # The old recent-candle bridge is redundant in M1 1s-bridge mode (same as
    # the sequential flow) -- disable it around the historical fetch.
    saved_flag = BRIDGE_FETCH_ENABLED
    globals()['BRIDGE_FETCH_ENABLED'] = False
    stagger = max(0.0, float(M1_INTRA_ASSET_DELAY))

    async def _bridge_task():
        # Small stagger so the historical workers' first batches go out first
        # and we never fire 6 requests in the exact same millisecond.
        if stagger > 0:
            await asyncio.sleep(stagger)
        try:
            return await fetch_1s_and_aggregate_to_1m(asset, idx=idx, total=total)
        except asyncio.TimeoutError:
            logmsg(f"[m1par:{asset.symbol}] 1s bridge timeout (non-fatal)")
            return [], 0
        except Exception as e:
            logmsg(f"[m1par:{asset.symbol}] 1s bridge failed (non-fatal): {e}")
            return [], 0

    try:
        bridge_task = asyncio.ensure_future(_bridge_task())
        hist_task = asyncio.ensure_future(
            fetch_candles_with_retry(asset, max_retries=MAX_FETCH_RETRIES, idx=idx, total=total)
        )
        # v3.0.42 (أمر المالك: «في ثانيتن وفي الشارت مرت 30 ثانية لكي تم طبعها
        # ماذا قلت انا سابقا يجب ان يكون كل شيئ سريع»): الجلب التاريخي أولاً —
        # on_hist يُستدعى لحظة وصول الشموع التاريخية فيطبع الشارت فورًا، ولا
        # انتظار لجسر 1s (سد فجوة آخر ~6 شموع فقط) حتى مهلته M1_BRIDGE_TIMEOUT
        # = 30 ثانية حين لا يجيب السرفر على شموع الثواني. طريقة الجلب نفسها
        # حرفيًا — الترتيب فقط.
        candles_count, attempts = await hist_task
        if on_hist is not None:
            try:
                on_hist()
            except Exception:
                pass
        bridge_1m_candles, n_1s = await bridge_task
    finally:
        globals()['BRIDGE_FETCH_ENABLED'] = saved_flag
    logmsg(
        f"[m1par:{display}] parallel load done in {time.time() - _t0:.1f}s: "
        f"{n_1s} 1s -> {len(bridge_1m_candles)} 1m bridge + {candles_count} historical "
        f"(was bridge+1.0s sleep+historical sequential = ~8s)"
    )
    return bridge_1m_candles, n_1s, candles_count, attempts


async def _bridge_fetch_recent_candles(asset: Asset, existing_candles: list) -> list:
    """جلب جسري لآخر BRIDGE_FETCH_CANDLES شمعة لسد فجوة 4-5 شموع.

    Args:
        asset: كائن Asset
        existing_candles: قائمة الشموع التاريخية المُجلبَة مسبقاً

    Returns:
        قائمة مدمجة (تاريخي + جسري) مرتبة ومُزالة التكرار، أو existing_candles
        كما هي عند فشل الجلب (الأمان: لا تُكسر العملية أبداً).
    """
    # ── فحوصات الأمان الأولية ─────────────────────────────────────────────
    if not BRIDGE_FETCH_ENABLED:
        return existing_candles
    if not existing_candles or len(existing_candles) == 0:
        return existing_candles
    if CLIENT is None or CLIENT.api is None:
        return existing_candles
    if not getattr(getattr(CLIENT, 'api', None), 'state', None):
        return existing_candles
    if not getattr(CLIENT.api.state, 'check_accepted_connection', False):
        return existing_candles

    # ── إنشاء Semaphore بأمان (lazy init على الـ loop الحالي) ──────────────
    global _BRIDGE_FETCH_SEMAPHORE
    if _BRIDGE_FETCH_SEMAPHORE is None:
        try:
            _BRIDGE_FETCH_SEMAPHORE = asyncio.Semaphore(BRIDGE_FETCH_SEMAPHORE_LIMIT)
        except RuntimeError:
            # الـ loop غير جاهز — تُرجع existing_candles دون كسر العمل
            return existing_candles

    try:
        async with _BRIDGE_FETCH_SEMAPHORE:
            is_sub_minute = PERIOD_SECONDS < 60
            # ✨ السر: استخدم time.time() الحالي (وليس T0 عند بداية الجلب التاريخي)
            bridge_end_time = int(time.time())
            bridge_candles = []

            if is_sub_minute:
                # ── للثواني الفرعية: جلب 1s ثم تجميع محلياً ──────────────────
                # هامش 5x لضمان تغطية كاملة للفجوة الزمنية الكبيرة المحتملة
                # (BRIDGE_FETCH_CANDLES=15 × PERIOD_SECONDS=5 × 5 = 375 ثانية من شموع 1s)
                # هذا يضمن أن الجسر يغطي 75 شمعة 5s — أكثر من كافٍ لأي فجوة
                bridge_1s_offset = BRIDGE_FETCH_CANDLES * PERIOD_SECONDS * 5
                try:
                    bridge_1s = await asyncio.wait_for(
                        CLIENT.get_candles(
                            asset.api_symbol,
                            bridge_end_time,
                            bridge_1s_offset,
                            1  # period=1 (1s candles — مدعوم دائماً من الخادم)
                        ),
                        timeout=BRIDGE_FETCH_TIMEOUT,
                    )
                except asyncio.TimeoutError:
                    logmsg(f"[bridge:{asset.symbol}] 1s fetch timeout (non-fatal)")
                    return existing_candles
                except Exception as e:
                    logmsg(f"[bridge:{asset.symbol}] 1s fetch failed (non-fatal): {e}")
                    return existing_candles

                if not bridge_1s:
                    return existing_candles

                # تنسيق شموع 1s
                bridge_formatted = []
                for c in bridge_1s:
                    if not isinstance(c, dict):
                        continue
                    try:
                        ts = int(float(c.get("time", c.get("timestamp", 0))))
                        aligned = _align_time(ts, period_seconds=1)
                        o = float(c.get("open", 0) or 0)
                        h = float(c.get("high", c.get("max", 0)) or 0)
                        l = float(c.get("low", c.get("min", 0)) or 0)
                        cl = float(c.get("close", c.get("c", 0)) or 0)
                        if o > 0 and h > 0 and l > 0 and cl > 0:
                            bridge_formatted.append({
                                'time': aligned, 'open': o, 'high': h,
                                'low': l, 'close': cl, 'volume': 1
                            })
                    except Exception:
                        continue

                # تجميع الـ 1s إلى الإطار الزمني المطلوب (5s/10s/15s/30s)
                bridge_candles = _aggregate_sub_minute(bridge_formatted, PERIOD_SECONDS)
            else:
                # ── لإطارات 60s+: استخدام _fetch_historical_batch مباشرة ──
                # لماذا؟ get_candles تُعيد subscribe للـ WebSocket مما يتعارض مع
                # realtime_stream الذي يعمل في الخلفية. _fetch_historical_batch
                # يستخدم event_name فريد (مع index) ولا يُعيد subscribe.
                # هذا يحل مشكلة "الفجوة عادت في M1+".
                bridge_offset = PERIOD_SECONDS * BRIDGE_FETCH_CANDLES
                # index فريد لتجنب التعارض مع get_historical_candles السابق
                _bridge_index = next(_request_counter)
                try:
                    bridge_raw = await asyncio.wait_for(
                        CLIENT._fetch_historical_batch(
                            asset.api_symbol,
                            bridge_end_time,
                            bridge_offset,
                            PERIOD_SECONDS,
                            _bridge_index,
                            BRIDGE_FETCH_TIMEOUT
                        ),
                        timeout=BRIDGE_FETCH_TIMEOUT + 5,  # هامش 5s إضافي
                    )
                except asyncio.TimeoutError:
                    logmsg(f"[bridge:{asset.symbol}] fetch timeout (non-fatal)")
                    return existing_candles
                except Exception as e:
                    logmsg(f"[bridge:{asset.symbol}] fetch failed (non-fatal): {e}")
                    return existing_candles

                if not bridge_raw:
                    return existing_candles

                # تحويل النتيجة عبر _parse_historical_candles (نفس آلية get_historical_candles)
                try:
                    bridge_parsed = CLIENT._parse_historical_candles(bridge_raw)
                except Exception:
                    bridge_parsed = []

                if not bridge_parsed:
                    return existing_candles

                # تنسيق شموع الجسر
                for c in bridge_parsed:
                    if not isinstance(c, dict):
                        continue
                    try:
                        ts = int(c.get("time", c.get("timestamp", 0)))
                        aligned = _align_time(ts, period_seconds=PERIOD_SECONDS)
                        o = float(c.get("open", 0) or 0)
                        h = float(c.get("high", 0) or 0)
                        l = float(c.get("low", 0) or 0)
                        cl = float(c.get("close", 0) or 0)
                        if o > 0 and h > 0 and l > 0 and cl > 0:
                            bridge_candles.append({
                                'time': aligned, 'open': o, 'high': h,
                                'low': l, 'close': cl, 'volume': 1
                            })
                    except Exception:
                        continue

            if not bridge_candles:
                return existing_candles

            # ── v3.0.17 (fix 5, أمر المالك): نفس دالة الدمج الآمن ──────────
            # كانت الشمعة الجسرية تستبدل التاريخية حتى في الشمعة المتشكلة
            # فتعود للخلف عن التيكات الحية التي وصلت أثناء الجلب. الجسر لقطة
            # أحدث من الجلب التاريخي → مقعد «الحية»، والتاريخي مقعد السيرفر:
            # المغلقة تبقى والتشكلة تُوسَّع لا تُستبدل. (الترتيب وإزالة التكرار
            # تحدثان داخل الدالة نفسها)
            result = _merge_live_and_server(bridge_candles, existing_candles, PERIOD_SECONDS)

            # قص إلى INITIAL_CANDLES (نفس سلوك الكود الأصلي)
            result = result[-INITIAL_CANDLES:]

            # تسجيل بسيط (فقط إذا تم إضافة شموع جديدة فعلية)
            added = len(result) - len(existing_candles)
            if added > 0:
                logmsg(f"[bridge:{asset.symbol}] +{added} new candles bridged (total {len(result)})")

            return result

    except Exception as e:
        # ── الأمان النهائي: لا تُكسر الجلب التاريخي أبداً ──────────────────
        try:
            logmsg(f"[bridge:{asset.symbol}] bridge fetch error (non-fatal): {e}")
        except Exception:
            pass
        return existing_candles



def _web_pair_name(api_symbol):
    """Convert api_symbol (e.g. AUDCAD_otc) -> display pair name (AUDCAD-OTCq)."""
    s = api_symbol.strip()
    if s.lower().endswith("_otc"):
        return s[:-4].upper() + "-OTCq"
    return s.upper()

_web_latest_tick = {}   # pair_name -> {"price": float, "time": int, "digits": int, "ts": ms}

# ==============================================================================
# ===== CHART DATA VALIDATION GATE (لا تُرسَل الشموع إلى الشارت قبل التحقق) =====
# ==============================================================================
# User report: "أرى الشموع بطريقة غريبة — اجعله لا يرسلها إلى الشارت حتى
# يتأكد أنه حمّلها". Root cause: realtime_stream pushes a full-resync to the
# web store as soon as ONE live candle closes -- BEFORE the historical fetch
# finishes. The chart then renders 1-3 sparse live candles (+ flat gap
# fillers) which look strange, and only later gets the real history.
# Fix (double gate):
#   1) SERVER: /api/candles refuses to serve a pair until its data passes
#      _validate_chart_candles() (complete history, sane OHLC, aligned stamps).
#   2) CLIENT: fetchFullCandles() re-checks sanity before chart.setData().
CHART_VALIDATE_ENABLED = True
CHART_VALIDATE_MIN_CANDLES = 50       # never serve a pair below this candle count
CHART_VALIDATE_MAX_BAD_RATIO = 0.02   # max fraction of structurally-broken candles
CHART_VALIDATE_MAX_GAP_RATIO = 0.30   # max fraction of missing periods inside the span
CHART_VALIDATE_GAP_TOLERANCE = 1800   # holes bigger than this = market closed, not gaps



def _pair_name_to_api(pair_name):
    """Reverse of _web_pair_name: 'USDDZD-OTCq' -> 'USDDZD_otc'."""
    s = (pair_name or "").strip()
    if s.endswith("-OTCq"):
        return s[:-5] + "_otc"
    if s.endswith("-OTC"):
        return s[:-4] + "_otc"
    return s


def _validate_chart_candles(candles, period_seconds=None, min_count=None):
    """Verify candle data is complete and sane BEFORE it goes to the chart.

    Returns (ok, reason, cleaned):
      ok      -- True when the dataset may be rendered on the chart
      reason  -- rejection reason string (for the log / status line)
      cleaned -- sorted, de-duplicated, structurally-valid candles (when ok)
    """
    try:
        p = int(period_seconds) if period_seconds else int(PERIOD_SECONDS)
    except Exception:
        p = 60
    if not CHART_VALIDATE_ENABLED:
        return True, "disabled", list(candles or [])
    if not candles:
        return False, "empty", []
    # 1) per-candle structural sanity: positive OHLC + high/low envelope
    good, bad = [], 0
    for c in candles:
        try:
            t = int(float(c.get("time", 0)))
            o = float(c.get("open", 0)); h = float(c.get("high", 0))
            l = float(c.get("low", 0)); cl = float(c.get("close", 0))
        except Exception:
            bad += 1; continue
        if t <= 0 or o <= 0 or h <= 0 or l <= 0 or cl <= 0:
            bad += 1; continue
        # v3.0.17 (fix 4, أمر المالك): بيانات Quotex تحوي أحيانًا high أقل
        # من open/close أو low أكبر منهما بفارق طفيف — كانت الشمعة تُحذف
        # بصمت (bad += 1; continue) فتختفي من الرسم دون أثر. التصحيح بدل
        # الحذف: h = max(h, o, cl) و l = min(l, o, cl)
        h = max(h, o, cl)
        l = min(l, o, cl)
        good.append({"time": t, "open": o, "high": h, "low": l, "close": cl,
                     "volume": c.get("volume", 1)})
    if not good:
        return False, "all candles structurally invalid", []
    if bad / max(len(good) + bad, 1) > CHART_VALIDATE_MAX_BAD_RATIO:
        return False, f"too many malformed candles ({bad})", []
    # 2) sort + de-duplicate by timestamp
    good.sort(key=lambda x: x["time"])
    seen, dedup = set(), []
    for c in good:
        if c["time"] in seen:
            continue
        seen.add(c["time"])
        dedup.append(c)
    # 3) minimum candle count (a couple of live candles is NOT chart-ready)
    #    v3.0.38 (أمر المالك: الأيام تنزل حتى 0.01 يوم — «0.8 0,6 0,5 0,4 0,1
    #    0,01 اقصى شيئ»): الحد الأدنى يتكيف مع امتداد البيانات نفسها — عمق
    #    صريح صغير (0.01 يوم على 1m = 14 شمعة مثلًا) يجب أن يُعرض كاملًا ولا
    #    يرفضه حد الـ50؛ والقاعدة 50 تبقى للامتداد الطبيعي كما هي.
    mn = int(min_count) if min_count else CHART_VALIDATE_MIN_CANDLES
    try:
        if len(dedup) > 1 and p > 0:
            _imp = (dedup[-1]["time"] - dedup[0]["time"]) // p + 1
            if _imp < mn:
                mn = max(1, int(_imp * 0.8))     # تسامح شمعة/فجوة عند حدود الطلب الصغير
    except Exception:
        pass
    if len(dedup) < mn:
        return False, f"only {len(dedup)} candles (need {mn})", []
    # 4) timestamps aligned to period boundaries (98% tolerance)
    try:
        tz = _get_tz_offset()
    except Exception:
        tz = 0
    aligned = sum(1 for c in dedup if (c["time"] % p == 0) or ((c["time"] + tz) % p == 0))
    if aligned / len(dedup) < 0.98:
        return False, f"timestamps misaligned ({aligned}/{len(dedup)})", []
    # 5) gap coverage: missing periods inside the covered span. Holes larger
    #    than GAP_TOLERANCE (market closed / session break) are excluded from
    #    BOTH the expected count and the missing count.
    if p > 0:
        span = dedup[-1]["time"] - dedup[0]["time"]
        if span > 0:
            tol = max(CHART_VALIDATE_GAP_TOLERANCE, 30 * p)
            big_hole_slots = 0
            for i in range(1, len(dedup)):
                d = dedup[i]["time"] - dedup[i - 1]["time"]
                if d - p > tol:
                    big_hole_slots += (d - p) // p
            expected = span // p + 1 - big_hole_slots
            missing = expected - len(dedup)
            if expected > 0 and missing / expected > CHART_VALIDATE_MAX_GAP_RATIO:
                return False, f"too many missing candles ({missing}/{expected})", []
    return True, "ok", dedup



def _web_update_asset(asset, full_resync=False):
    """Called after every candle update -- pushes data to web candle store.

    v9.0: OPTIMIZED for max-speed live ticks.
      - Default (full_resync=False): only updates _web_latest_tick (cheap, ~1µs).
        Used by realtime_stream on every tick. Does NOT copy the full candle list.
      - full_resync=True: refreshes the full _web_candle_store[pair] entry.
        Used after initial historical fetch and on candle close (new candle started).

    v11.1 COUNTDOWN FIX (العداد التنازلي الثابت):
      Internal candle stamps carry the local TZ offset (_align_time adds it for
      the MT4/HST local-time convention). The browser countdown in BADI-CHARTS
      (drawCountdown) computes remaining = last.time + tf - Date.now()/1000,
      and Date.now() is TRUE UTC -- so TZ-shifted stamps pinned the countdown
      at a constant number (e.g. "60"/"61" on UTC+1, "06" on UTC+6) instead of
      counting down 59..00. Convert stamps back to true UTC at this web
      boundary: the chart then shows the correct local time on the axis AND a
      live per-second countdown. The MT4/HST path keeps its shifted stamps.

    v3.0.28 — قيد المحو (wipe guard): بعد حفظ عمق جديد من بطاقة الإعدادات يُمسح
      المخزن، وهذه الدالة كانت تعيد بناءه فورًا من كائن العملة القديم (بثها ما
      زال حيًّا / web_candle_refresher / كاتب MT4) فيعود الشارت القديم قبل
      اكتمال الجلب الجديد («لماذا ضغطت مازلت اراها»). الآن: كاتب يحمل رمز الجلب
      الجديد (معلَّم في _load_on_demand_asset) يُسمح له ويُرفع القيد، وأي كاتب
      آخر يُحجب حتى يصل المالك أو تنقضي مهلة الأمان — الشارت يبقى ممحوًّا مع
      دائرة التحميل مثل الوضع الافتراضي حرفيًا.
    """
    if not asset.candles:
        return
    pair = _web_pair_name(asset.api_symbol)
    if not _wipe_guard_ok(pair.lower(), getattr(asset, "_badi_wipe_tok", "")):
        return                 # قيد المحو نشط — كاتب قديم، لا عودة للشموع القديمة (v3.0.28)
    try:
        digits = asset.digits(asset.price) if asset.price else 5
    except Exception:
        digits = 5
    last_c = asset.candles[-1]
    now_ms = int(time.time() * 1000)
    try:
        tz_off = int(_get_tz_offset())
    except Exception:
        tz_off = 0

    # ===== التيك الحي (المرحلة 13): كل تيك من بث المقياس الأساسي =====
    try:
        _studio_live_tick(asset.api_symbol, int(last_c.get("time", 0)), float(asset.price or 0))
    except Exception:
        pass

    # Always update the lightweight tick cache (fast path for /api/last-tick).
    # This is what the chart polls at 50ms -- must be O(1).
    with _web_candle_lock:
        _web_latest_tick[pair] = {
            "price": float(asset.price) if asset.price else float(last_c.get("close", 0)),
            "time": int(last_c.get("time", 0)) - tz_off,
            "open": float(last_c.get("open", 0)),
            "high": float(last_c.get("high", 0)),
            "low": float(last_c.get("low", 0)),
            "close": float(last_c.get("close", 0)),
            "digits": digits,
            "ts": now_ms,
        }
        _web_push_stats["total_pushes"] += 1
        _web_push_stats["last_push_time"] = now_ms

    # Only do the heavy full-candle copy when explicitly requested.
    # realtime_stream calls _web_update_asset(asset, full_resync=True) only on
    # candle CLOSE (new candle started), not on every tick.
    if full_resync:
        # v11.1: convert shifted stamps to true UTC for the web chart (see
        # COUNTDOWN FIX note above). TZ offsets are always whole minutes, so
        # period alignment is preserved for every supported timeframe.
        candles_copy = []
        for c in asset.candles[-3000:]:
            d = dict(c)
            d["time"] = int(c.get("time", 0)) - tz_off
            candles_copy.append(d)
        # v11.0 validation gate: mark the entry chart-ready ONLY when the
        # candle set passes completeness/sanity checks. Until then /api/candles
        # keeps the chart page on the loading overlay instead of drawing
        # strange partial data.
        ok, reason, cleaned = _validate_chart_candles(candles_copy)
        with _web_candle_lock:
            _web_candle_store[pair] = {
                "pair": pair,
                "digits": digits,
                "candles": cleaned if ok else candles_copy,
                "validated": ok,
                "validateReason": None if ok else reason,
                "lastUpdate": now_ms,
            }
        if not ok:
            logmsg(f"[web:{pair}] candles NOT chart-ready yet: {reason} "
                   f"({len(candles_copy)} candles) -- holding them back from the chart")

    # ===== مرآة الاستوديو (المرحلة 11): نفس دفعة QML syncFull =====
    # العملة الحالية في المرآة + فريمها الأساسي 1m → حدّث شموعها في الحالة.
    try:
        _studio_feed_from_store(pair, 60, full_resync)
    except Exception:
        pass

# ==============================================================================
# v12.0 MULTI-TIMEFRAME BACKGROUND LOADER (5S / 1M / 5M)
# ==============================================================================
# User request: "عندما يتم تحميل فريم 1 دقيقة للعملة تلك نذهب الى تحميل فريم
# 5 ثواني وفريم 5 دقائق في الخلفية ... بخصوص فريم 5 ثواني نريد تحميل 1 يوم
# ... ولا تنسى يمكننا تنزيل شموع تلك على شكل ملف جيسون"
#
# Flow:
#   1) The M1 flow loads an asset exactly as before (startup or on-demand).
#   2) As soon as the M1 store entry passes chart validation, the asset is
#      enqueued for TWO background jobs:
#        - 5S: 1 full day of 5-second candles (86,400s -> ~17,280 candles)
#        - 5M: TF_5M_CANDLES 5-minute candles (default 700 ~= 2.4 days)
#      ONE background worker on ASYNC_LOOP processes them serially so the
#      broker WebSocket is never hammered by parallel history requests.
#   3) Live ticks from the asset's running stream feed in-memory per-timeframe
#      builders (same shifted-clock convention as asset.candles; _align_time).
#   4) /api/candles?tf=5S|5M, /api/last-tick?tf=..., /api/tf-status serve the
#      extra timeframes; /api/export downloads the FULL dataset as JSON file.
#   5) Candle stamps are converted back to true UTC at the web boundary
#      (same v11.1 countdown fix as _web_update_asset).
# ==============================================================================
TF_ACTIVE_SECONDS = (5, 10, 15, 30, 300, 600, 900, 1800, 3600, 14400)
                                     # v3.0.1 (أمر المالك: «تضيف الفريمات التي في
                                     # التطبيق»): 5s·5m كالأصل + فريمات شريط التطبيق
                                     # 10m·15m·30m·1H — و1m هو المقياس الأساسي نفسه
                                     # (PERIOD_SECONDS=60).
                                     # v3.0.55 (أمر المالك 2026-11-23: «ضف فريم 10
                                     # ثواني وفريم 15 ثانية وفريم 30 ثانية وفريم 4
                                     # ساعات»): فريمات الثواني 10s·15s·30s بنفس طريقة
                                     # 5s تمامًا (فرعها الخاص)، و4H بالطريقة الموحّدة
                                     # العادية مثل 1m.
TF_5S_HISTORY_DAYS = 1.0               # 5S: load 1 day (user request)   [verbatim]
TF_5S_CANDLES = 2000                   # v3.0.17 (أمر المالك: «ضع سحب شموع 5 ثواني
                                       # 2000 وليس 700 اوق»): عمق فريم 5S حرفيًا
                                       # بالشموع عبر طريقتها الخاصة (كان 700 في
                                       # v3.0.16، وقبلها أرضية 0.25 يوم = 21600s)
TF_5M_CANDLES = 700                    # 5M: same default depth as M1 (INITIAL_CANDLES)
TF_SERVE_MAX = 5000                    # /api/candles serves at most this many tf candles
TF_SERVE_HARD_MAX = 250000             # &limit= cap (v12.1: full N-day views)
TF_KEEP_MAX = {5: 40000, 10: 20000, 15: 13000, 30: 7000, 300: 3000, 14400: 3000}
                                       # engine memory caps (>= 2 days of each tf;
                                       # v3.0.55: the same >= 2-day span for the new
                                       # seconds frames, 4H like 5M)
TF_DAYS_MIN = 0.01                     # v12.1: minimum days accepted by /api/tf-load —
                                       # v3.0.38 (أمر المالك: «يمكنه ان ينزل تحت 1 يوم مثلا
                                       # 0.8 0,6 0,5 0,4 0,1 0,01 اقصى شيئ»): الحد الأدنى
                                       # 0.01 يوم بدل 0.25 — طريقة التحميل نفسها حرفيًا
TF_DAYS_DEFAULT = {5: 1.0, 10: 1.0, 15: 1.0, 30: 1.0, 300: 3.0}
                                       # v12.1: dialog default per timeframe (v3.0.55:
                                       # the seconds frames default 1 day like 5S)
TF_DAYS_LIMITS = {5: 1.0, 10: 1.0, 15: 1.0, 30: 1.0, 300: 180.0}
# v3.0.63: entries 5/10/15/30 (seconds frames) NO LONGER clamp explicit days
# requests — those take the unified HIST_MAX_DAYS cap (see applyHist,
# _load_tf_history, /api/tf-load). The dict stays verbatim for minute+ frames.
                                       # v12.2: dialog max per tf — 5S capped at 1 day
                                       # (user request); v3.0.55: 10s/15s/30s the same
                                       # 1-day cap (the 5S way), 4H stays on the
                                       # unified 30-day default exactly like 1M
TF_ENGINE_HARD_CAP = 250000            # v12.1: absolute builder cap per (sym, tf)
TF_REVALIDATE_INTERVAL = 300.0         # re-run the chart gate every 5 min per tf entry
_TF_BG_STATE = {}                      # api_symbol -> {"requested": bool, "5"/"300": {...}}
_TF_BG_LOCK = threading.RLock()
_TF_CANDLES = {}                       # (api_symbol, tf_sec) -> [candles, internal clock]
_TF_LAST_PRICE = {}                    # (api_symbol, tf_sec) -> last tick price
_TF_CAPS = {}                          # v12.1: (api_symbol, tf_sec) -> live-builder cap
_TF_BG_QUEUE = None                    # asyncio.Queue (created inside the worker loop)
_TF_BG_WORKER = None
_TF_BG_QUEUE_EVT = threading.Event()
_web_tf_store = {}                     # "pair|sec" -> store entry (M1 entry shape + periodSeconds)
_web_tf_tick = {}                      # "pair|sec" -> tick cache (same shape as _web_latest_tick)



def _tf_store_key(pair, tf_sec):
    return f"{pair}|{int(tf_sec)}"



def _tf_set_state(sym, tf_sec, **kw):
    with _TF_BG_LOCK:
        st = _TF_BG_STATE.setdefault(sym, {})
        sub = st.setdefault(str(int(tf_sec)), {})
        sub.update(kw)
        return sub



def _tf_get_state(sym, tf_sec):
    with _TF_BG_LOCK:
        return dict(_TF_BG_STATE.get(sym, {}).get(str(int(tf_sec)), {}) or {})



def _tf_update_tick(api_symbol, tf_sec, ts, price):
    """Feed ONE tick into the in-memory builder (internal shifted clock).

    Returns True when a NEW candle was appended (caller should full_resync);
    False for in-place updates / late ticks / no change."""
    key = (api_symbol, int(tf_sec))
    try:
        aligned = _align_time(int(ts), int(tf_sec))
        price = float(price)
    except Exception:
        return False
    if aligned <= 0 or price <= 0:
        return False
    with _TF_BG_LOCK:
        cs = _TF_CANDLES.get(key)
        appended = False
        if cs is None:
            cs = []
            _TF_CANDLES[key] = cs
        if cs:
            last = cs[-1]
            if aligned < last["time"]:
                return False                      # late tick for a closed candle
            if aligned == last["time"]:
                if price == _TF_LAST_PRICE.get(key):
                    return False                  # unchanged price -> no push needed
                if price > last["high"]: last["high"] = price
                if price < last["low"]: last["low"] = price
                last["close"] = price
                last["volume"] += 1
            else:
                cs.append({"time": aligned, "open": price, "high": price,
                           "low": price, "close": price, "volume": 1})
                appended = True
                cap = _TF_CAPS.get(key) or TF_KEEP_MAX.get(int(tf_sec), 5000)
                if len(cs) > cap:
                    del cs[:len(cs) - cap]
        else:
            cs.append({"time": aligned, "open": price, "high": price,
                       "low": price, "close": price, "volume": 1})
            appended = True
        _TF_LAST_PRICE[key] = price
    return appended



def _web_tf_validated(pair, tf_sec):
    """True when the per-tf store entry passed chart validation."""
    with _web_candle_lock:
        entry = _web_tf_store.get(_tf_store_key(pair, tf_sec))
        if entry is None:
            pl = pair.lower()
            for k, v in _web_tf_store.items():
                if k.endswith(f"|{int(tf_sec)}") and k.split("|")[0].lower() == pl:
                    entry = v
                    break
    return bool(entry and entry.get("validated"))



def _web_update_tf(api_symbol, tf_sec, full_resync=False, days=None, wipe_tok=""):
    """Push a timeframe builder's candles into the per-tf web store.

    Same v11.1 countdown convention as _web_update_asset: internal shifted
    stamps are converted back to true UTC at this boundary, so the browser
    countdown counts down correctly for 5S/5M candles too.
    The FULL dataset is stored (for /api/export); /api/candles serves the
    newest TF_SERVE_MAX candles to keep the 500ms poll light.
    v12.1: `days` records the requested history depth on the store entry so
    the chart page can detect a depth change and refetch the full set.
    v3.0.28: `wipe_tok` — رمز قيد المحو: كاتب بلا رمز (باني فريم قديم) يُحجب
    بينما قيد المحو نشط على مخزن هذا الفريم، ومالك الجلب الجديد (الرمز معه
    من _load_tf_history) يُسمح له ويُرفع القيد عند أول كتابة له."""
    sym = (api_symbol or "").strip()
    if not sym:
        return
    tf_sec = int(tf_sec)
    pair = _web_pair_name(sym)
    key = _tf_store_key(pair, tf_sec)
    # v3.0.28: رمز الكاتب = الرمز المُمرَّر صراحةً أو رمز المالك المُسجَّل من
    # _load_tf_history لهذا (العملة، الفريم) — الكتّاب الآخرون بلا رمز يُحجبون.
    _wg_tok = str(wipe_tok or "") or str(_TF_WIPE_OWNER.get((sym, tf_sec), "") or "")
    if not _wipe_guard_ok(key.lower(), _wg_tok):
        return                 # قيد المحو نشط — لا عودة للشموع القديمة (v3.0.28)
    if _wg_tok and str(_TF_WIPE_OWNER.get((sym, tf_sec), "") or "") == _wg_tok:
        try:
            _TF_WIPE_OWNER.pop((sym, tf_sec), None)   # المالك كتب — السجل انتهى
        except Exception:
            pass
    try:
        tz_off = int(_get_tz_offset())
    except Exception:
        tz_off = 0
    now_ms = int(time.time() * 1000)
    with _TF_BG_LOCK:
        cs = _TF_CANDLES.get((sym, tf_sec))
        if not cs:
            return
        snap = list(cs)
        price = _TF_LAST_PRICE.get((sym, tf_sec)) or float(snap[-1]["close"])
    try:
        digits = _resolve_digits(sym, price)
    except Exception:
        digits = 5
    with _web_candle_lock:
        _web_tf_tick[key] = {
            "price": float(price),
            "time": int(snap[-1]["time"]) - tz_off,
            "open": float(snap[-1]["open"]), "high": float(snap[-1]["high"]),
            "low": float(snap[-1]["low"]), "close": float(snap[-1]["close"]),
            "digits": digits, "ts": now_ms,
        }
        _web_push_stats["total_pushes"] += 1
        _web_push_stats["last_push_time"] = now_ms
        if full_resync:
            entry = _web_tf_store.get(key)
            already_ok = bool(entry and entry.get("validated"))
            need_reval = (not already_ok) or (
                now_ms - (entry.get("lastValidateMs") or 0) > TF_REVALIDATE_INTERVAL * 1000)
            candles_copy = []
            for c in snap:
                d = dict(c)
                d["time"] = int(c.get("time", 0)) - tz_off
                candles_copy.append(d)
            if need_reval:
                ok, reason, cleaned = _validate_chart_candles(candles_copy, period_seconds=tf_sec)
            else:
                ok, reason, cleaned = True, "ok", candles_copy
            _web_tf_store[key] = {
                "pair": pair,
                "digits": digits,
                "candles": cleaned if ok else candles_copy,
                "validated": bool(ok),
                "validateReason": None if ok else reason,
                "lastUpdate": now_ms,
                "lastValidateMs": now_ms if need_reval else (entry.get("lastValidateMs") or 0),
                "periodSeconds": tf_sec,
                "timeframe": _tf_label(tf_sec),
                "days": days if days is not None else (entry.get("days") if entry else None),
            }
            if not ok:
                logmsg(f"[web-tf:{pair}:{_tf_label(tf_sec)}] candles NOT chart-ready: "
                       f"{reason} ({len(candles_copy)}) -- holding them back")

            # ===== مرآة الاستوديو (المرحلة 11): فريم المرآة الحالي =====
            try:
                _studio_feed_from_store(pair, tf_sec, full_resync)
            except Exception:
                pass



def _tf_stream_tick(api_symbol, ts, price, new_candle=False):
    # ===== مرآة الاستوديو (المرحلة 11): لفّ شمعة = إشعار أحادي =====
    if new_candle:
        try:
            _studio_note_new_candle(api_symbol)
        except Exception:
            pass
    # ===== التيك الحي (المرحلة 13): كل تيك يُدمج ويُدفع فورًا مثل m62 =====
    try:
        _studio_live_tick(api_symbol, ts, price)
    except Exception:
        pass

    """Per-tick hook from realtime_stream: feed builders + push the web store.
    Zero-cost when the asset has no background timeframes registered."""
    with _TF_BG_LOCK:
        st = _TF_BG_STATE.get(api_symbol)
        if not st or not st.get("requested"):
            return
    for tf_sec in TF_ACTIVE_SECONDS:
        if tf_sec == PERIOD_SECONDS:
            continue
        try:
            appended = _tf_update_tick(api_symbol, tf_sec, ts, price)
            _web_update_tf(api_symbol, tf_sec, full_resync=(appended or new_candle))
        except Exception:
            pass



async def _load_tf_history(api_symbol, tf_sec, days=None, candles=None, wipe_tok=""):
    """Fetch one timeframe's history in the background and seed its builder.

    v12.1: `days` (from the chart page dialog /api/tf-load) sets the history
    depth directly:
        5S: days * 86400 seconds back
        5M: days * 86400 seconds back   (default TF_5M_CANDLES candles)
    The live-builder memory cap is widened to hold the requested depth
    (bounded by TF_ENGINE_HARD_CAP).
    v3.0.17 (أمر المالك: «ضع سحب شموع 5 ثواني 2000 وليس 700» + «طريقة 5S
    لديها طريقتها الخاصة لا تغيرها»): `candles` يعطي عمق 5S حرفيًا
    بالشموع عبر طريقتها الخاصة نفسها — 1m فما فوق تبقى بمسار الأيام كما هو:
    5S: TF_5S_CANDLES (2000) via its OWN special method — the same machinery
        as fetch_subsecond_history(target_candles): secs_back = target × sec
        × 1.05, the browser-style chunked fetch (native period=5, fallback:
        1s fetch + local aggregation), then exactly the last `target` candles.
    5M: TF_5M_CANDLES candles via the same chunked fetch (period=300).
    Broker stamps are true UTC -> moved onto the internal shifted clock and
    aligned to the tf boundary, exactly like the live tick path.
    v3.0.45 (أمر المالك: «لكل الفريمات من 1 دقيقة الى 1 ساعة تكون طريقة الجلب
    نفسها … ويجب ان تجلب 700 شمعة فقط وليس 2000»): `candles` صار يخدم أيضًا
    الفريمات 1m–1h بالطلب الموحّد — نفس المعادلة حرفيًا (target×sec×1.05
    seconds back) وبنفس الجلب الموازي لفريم الدقيقة (v3.0.26) وبالقصّ النهائي
    آخر `target` شمعة بالضبط — فكل الفريمات تُطلب بالطريقة نفسها وبالعدد نفسه
    (700)، و5S بطريقتها الخاصة 2000 كما هي حرفيًا لم تُمَس.
    v3.0.28: `wipe_tok` — رمز قيد المحو المُمرَّر مع الطلب: قبل الكتابة النهائية
    في مخزن الفريم يُسجَّل كمالك مُصرَّح له، فتُطلق سران المخزن عند وصول بيانات
    هذا الطلب تحديدًا (قيد المحو يمنع كل الكتّاب القدامى قبله)."""
    sym = (api_symbol or "").strip()
    tf_sec = int(tf_sec)
    label = _tf_label(tf_sec)
    if CLIENT is None or CLIENT.api is None:
        _tf_set_state(sym, tf_sec, status="error", error="not connected")
        return
    try:
        days = float(days) if days is not None else None
    except (TypeError, ValueError):
        days = None
    try:
        candles = int(candles) if candles is not None else None
    except (TypeError, ValueError):
        candles = None
    # v3.0.61: طلب أيام صريح؟ يُحسم هنا قبل أي فرع يعيد حساب days/target، فالقيمة
    # في هذا السطر هي ما أرسله الطالب حرفيًا: رمز قيد المحو = طلب بطاقة الإعدادات،
    # و(days بلا شموع) = طلب بطاقة أيام صفحة الشارت. التحميلات الافتراضية
    # (2000 شمعة لفريمات الثواني بطريقتها الخاصة / 700 للفريمات الأخرى) ليست
    # طلبات أيام إطلاقًا فلا تتأثر.
    _par_sub = bool(str(wipe_tok or "")) or (candles is None and days is not None and days > 0)
    target = None
    if candles is not None and candles > 0:
        # v3.0.17 (أمر المالك: «طريقة تحميل شموع 5 ثواني لديها طريقتها الخاصة
        # لا تغيرها» + «ضع سحب شموع 5 ثواني 2000 وليس 700 اوق»): عمق 5S حرفي
        # بالشموع بنفس معادلة الطريقة الخاصة fetch_subsecond_history حرفيًا
        # (secs_back = target × sec × 1.05) — بلا أرضية أيام: كانت تُقلَّص إلى
        # TF_DAYS_MIN=0.25 يوم = 21600s، وفي v3.0.16 كانت 700 — الآن 2000
        target = candles
        seconds_back = int(target * tf_sec * 1.05)
        days = round(seconds_back / 86400.0, 3)
        # v3.0.63: الطلب الصريح فقط (قيد المحو من بطاقة الإعدادات) — سعة المخزن
        # تتمدد لتحمل العمق المطلوب كما يفعل فرع الأيام أسفله حرفيًا؛ بدون هذا
        # كان الدمج النهائي يقصّ تحميلًا سليمًا إلى TF_KEEP_MAX (7000 لفريم 30
        # ثانية) بعد اكتماله. التحميلات الافتراضية (بلا قيد محو) تبقى بسعة
        # TF_KEEP_MAX كما هي حرفيًا.
        if _par_sub:
            _cap = min(int(seconds_back / tf_sec) + 2000, TF_ENGINE_HARD_CAP)
            with _TF_BG_LOCK:
                _TF_CAPS[(sym, tf_sec)] = _cap
    elif days is not None and days > 0:
        # v3.0.63: فريمات الثواني (5/10/15/30) لم تعد تخنق هنا إلى يوم واحد بصمت
        # (TF_DAYS_LIMITS كانت تحوّل «6 أيام» على 30 ثانية إلى يوم واحد قبل أي
        # جلب) — سقفها الحد الموحّد HIST_MAX_DAYS، وفريمات الدقيقة فما فوق
        # بسقوفها كما هي حرفيًا.
        _days_cap = float(HIST_MAX_DAYS) if tf_sec < 60 else float(TF_DAYS_LIMITS.get(tf_sec, 30.0))
        days = max(TF_DAYS_MIN, min(days, _days_cap))
        seconds_back = int(days * 86400)
        cap = min(int(seconds_back / tf_sec) + 2000, TF_ENGINE_HARD_CAP)
        with _TF_BG_LOCK:
            _TF_CAPS[(sym, tf_sec)] = cap
    elif tf_sec < 60:
        # v3.0.17: العمق الافتراضي لـ5S أيضًا بالطريقة الخاصة نفسها — 2000 شمعة
        # (كان 1 يوم ثم 700 — أمر المالك الآن: 2000)
        target = TF_5S_CANDLES
        seconds_back = int(target * tf_sec * 1.05)
        days = round(seconds_back / 86400.0, 3)
    else:
        seconds_back = int(TF_5M_CANDLES * tf_sec * 1.1)
        days = round(TF_5M_CANDLES * tf_sec / 86400, 2)
    _tf_set_state(sym, tf_sec, status="loading", seconds_back=seconds_back,
                  error=None, candles=0, days=days)
    logmsg(f"[tf:{sym}:{label}] background history fetch: {seconds_back}s "
           f"({days} day(s), {seconds_back / 86400:.2f}d)")
    raw = []
    # v3.0.79 (أمر المالك: «طريقة تحميل شموع الفريمات من 1 دقيقة الى مافوق يجب
    # ان تكون مثل فريم 1 دقيقة»): الدالة نفسها التي تحمّل شموع فريم 1m الأولى
    # تُستدعى أولًا لكل فريم ≥60 ثانية — CLIENT.get_historical_candles كما هي
    # حرفيًا بلا أي تعديل: تشترك أولًا في فريم الطلب (بدون الاشتراك لا يرد
    # السيرفر على دفعات history/load العميقة لفريم غير مشترك — نفس ما كشفه
    # إصلاح v3.0.63 للطلبات الصريحة) ثم 5 عمال بدفعات period×200 بنفس الإيقاع.
    # قبل هذا الإصلاح كان تبديل 5m/10m يمر بالجلب الموازي غير المشترك فلا
    # يرد السيرفر — «اين هي شموعها لماذا لا تضهر شموعها». فريمات الثواني
    # (<60) لا تدخل هنا إطلاقًا — طريقة 5S الخاصة كما هي حرفيًا لم تُمَس.
    if (_par_sub or tf_sec >= 60) and hasattr(CLIENT, "get_historical_candles"):
        # v3.0.63 (أمر المالك: «انضر كيف يتم تحميل تلك الشموع الاولى يجب ان تحمل
        # بنفس الطريقة»): الطلبات الصريحة (بطاقة الإعدادات برمز قيد المحو وبطاقة
        # أيام صفحة الشارت) تُحمَّل بطريقة الشموع الأولى نفسها حرفيًا —
        # CLIENT.get_historical_candles كما هي بلا أي تعديل: تشترك أولًا في فريم
        # الطلب (start_candles_stream داخليًا: instruments/update بفريم الطلب +
        # chart_notification + follow_candle — وهو ما كان مفقودًا في v3.0.61 فلا
        # يرد السيرفر على دفعات history/load العميقة لفريم غير المشترك) ثم 5 عمال
        # بدفعات period×FETCH_CHUNK_SIZE بنفس الإيقاع وقاعدة 95%. هذه هي الدالة
        # نفسها التي أثبت المالك أنها تجلب 30 ثانية × 6 أيام في ثانيتين من كود
        # آخر، وهي نفسها التي تحمّل الشموع الأولى لكل الفريمات. إن أعادت لا شيء
        # تبقى محاولة v3.0.61 ومسار المتصفح واحتياط الثواني كلها أسفلها بنفس
        # ترتيبها ومعاملاتها حرفيًا — لا يمكن أن يكون الإصدار أسوأ من سابقه.
        try:
            _tmo = max(120, int(seconds_back / 86400.0 * 120))
            _res = await asyncio.wait_for(
                CLIENT.get_historical_candles(
                    sym, int(seconds_back), tf_sec,
                    max_workers=FETCH_MAX_WORKERS),
                timeout=_tmo,
            )
            _conv = []
            for c in (_res or []):
                if not isinstance(c, dict):
                    continue
                try:
                    _t = int(c.get("time", c.get("timestamp", 0)) or 0)
                    _o = float(c.get("open", 0) or 0)
                    _h = float(c.get("high", c.get("max", 0)) or 0)
                    _l = float(c.get("low", c.get("min", 0)) or 0)
                    _c2 = float(c.get("close", 0) or 0)
                    if _t > 0 and _o > 0 and _h > 0 and _l > 0 and _c2 > 0:
                        _conv.append({"time": _t, "open": _o, "high": _h, "low": _l,
                                      "close": _c2,
                                      "volume": int(c.get("volume", c.get("vol", 0)) or 0)})
                except Exception:
                    continue
            raw = _conv
            logmsg(f"[tf:{sym}:{label}] first-candles method (same as initial load): "
                   f"{len(raw)} candles for {seconds_back}s back")
        except Exception as e:
            logmsg(f"[tf:{sym}:{label}] first-candles method failed: {e}")
            raw = []
    if not raw and tf_sec >= 60:
        # v3.0.26 (أمر المالك: «طريقة تحميل فريم 5 دقائق وفريم 10 وفريم 15
        # وفريم 30 وفريم 1 ساعة يجب ان يكون مثل فريم 1 دقيقة … من المفترض
        # 4 ثواني مثل فريم 1 دقيقة»): الفريمات من 1m فما فوق تُحمَّل بطريقة
        # فريم 1 دقيقة نفسها — الجلب الموازي بـ 5 عمال (نفس دفعة
        # period×FETCH_CHUNK_SIZE ونفس الإيقاع) فيُنجز أي عمق في ثوانٍ
        # بدل العامل المسلسل الواحد. بلا اشتراك — البث الحي لا يُلمس.
        try:
            raw = await _parallel_tf_history(sym, tf_sec, seconds_back)
        except Exception as e:
            logmsg(f"[tf:{sym}:{label}] parallel (1m-method) fetch failed: {e}")
            raw = []
    if not raw and tf_sec < 60 and _par_sub:
        # v3.0.61 (شكوى المالك: «كتبت 6 أيام على فريم 30 ثانية — أكثر من 300 ثانية
        # ولم يحمل إلا شمعتين، وكود الجلب نفسه جلبها من كود آخر في ثانيتين»):
        # طلبات الأيام الصريحة على فريمات الثواني تجرّب الجلب الموازي أولًا —
        # نفس دفعات period×200 التي أثبت المالك نفسها أنها تجلب 6 أيام من فريم
        # 30 ثانية في ثانيتين (مهلة 15 ثانية للدفعة = نفس سقف مسار browser-style
        # الحالي). إن أعادت لا شيء يبقى مسار 5S الخاص والاحتياطات كلها كما هي
        # حرفيًا تحته — فلا يكون الإصدار الجديد أسوأً من السابق في أي حالة.
        try:
            raw = await _parallel_tf_history(sym, tf_sec, seconds_back, timeout=15,
                                             allow_sub_minute=True)
        except Exception as e:
            logmsg(f"[tf:{sym}:{label}] parallel (1m-method) fetch failed: {e}")
            raw = []
    if not raw:
        # المسار القديم يبقى احتياطًا كما هو حرفيًا (والفريمات دون الدقيقة
        # — 5S — تمر هنا فقط بطريقتها الخاصة كما هي، لم تُمَس إطلاقًا).
        try:
            # subscribe=False: the asset's M1 stream is already running -- a second
            # stream subscription would disturb the live feed.
            raw = await browser_style_history(sym, tf_sec, seconds_back, subscribe=False)
        except Exception as e:
            logmsg(f"[tf:{sym}:{label}] native {label} fetch failed: {e}")
            raw = []
    if not raw and tf_sec < 60:
        # Fallback: fetch 1s candles and aggregate locally (subsecond pattern).
        try:
            one_s = await browser_style_history(sym, 1, seconds_back, subscribe=False)
            raw = _aggregate_sub_minute(one_s, tf_sec) if one_s else []
        except Exception as e:
            logmsg(f"[tf:{sym}:{label}] 1s fallback failed: {e}")
            raw = []
    if not raw:
        _tf_set_state(sym, tf_sec, status="error", error="no history returned")
        logmsg(f"[tf:{sym}:{label}] no history returned (market closed or fetch failed)")
        return
    for c in raw:
        try:
            c["time"] = _align_time(int(c["time"]), tf_sec)
        except Exception:
            pass
    raw.sort(key=lambda x: x["time"])
    seen, dedup = set(), []
    for c in raw:
        if c["time"] in seen:
            continue
        seen.add(c["time"])
        dedup.append(c)
    # v3.0.17: عقد الطريقة الخاصة (fetch_subsecond_history): آخر target شمعة
    # بالضبط — 5S تصل بعمقها الحرفي (2000)، والفريمات الأخرى target=None
    # فلا قصّ عليها (سلوكها كما هو حرفيًا)
    if target is not None and len(dedup) > target:
        dedup = dedup[-target:]
    # Merge with any live candles the builder collected while fetching
    # (live data wins on the same timestamp).
    key = (sym, tf_sec)
    with _TF_BG_LOCK:
        live = list(_TF_CANDLES.get(key, []))
        by_time = {c["time"]: c for c in dedup}
        by_time.update({c["time"]: c for c in live})
        merged = [by_time[t] for t in sorted(by_time)]
        cap = _TF_CAPS.get(key) or TF_KEEP_MAX.get(tf_sec, 5000)
        if len(merged) > cap:
            merged = merged[-cap:]
        _TF_CANDLES[key] = merged
    # v3.0.28: هذا الطلب هو مالك كتابة مخزن الفريم إن كان قيد المحو نشطًا له
    # (الرمز يصل مع الطلب من _request_tf) — الكتابة التالية (_web_update_tf
    # أسفل مباشرة) تُطلق سران المخزن وتُنهي قيد المحو لهذا الفريم فقط.
    try:
        if str(wipe_tok or ""):
            _TF_WIPE_OWNER[(sym, tf_sec)] = str(wipe_tok)
    except Exception:
        pass
    _web_update_tf(sym, tf_sec, full_resync=True, days=days)
    n = len(merged)
    ok = _web_tf_validated(_web_pair_name(sym), tf_sec)
    _tf_set_state(sym, tf_sec, status=("ready" if ok else "loading"),
                  candles=n, days=days, error=None)
    logmsg(f"[tf:{sym}:{label}] done: {n} candles ({days} day(s)) "
           f"({'ready' if ok else 'verification-pending'})")

# == ON-DEMAND ASSETS (web dashboard click-to-load) ============================
# When the user clicks an asset in the dashboard that is NOT part of the
# startup ASSET_LIST, it is loaded EXACTLY like the default asset:
#   1) live stream first (realtime_stream / subsecond_stream)
#   2) M1: 1s -> 1m bridge fetch (same as the default asset flow)
#   3) historical fetch with retry (fetch_candles_with_retry)
#   4) REPLACE/APPEND merge of the newest bridge candles (same as main loop)
#   5) full web resync -> the chart page picks the data up automatically
# All on-demand loads are serialized through ONE asyncio worker so the broker's
# WebSocket is never hammered by parallel history requests.
_on_demand_state = {}      # api_symbol -> {"status","started","last_requested","error","asset","candles"}
_on_demand_lock = threading.RLock()
_ON_DEMAND_MAX = 30        # hard cap of tracked on-demand assets per session
_on_demand_queue = None    # asyncio.Queue (created inside the worker loop)
_on_demand_worker = None   # concurrent.futures.Future handle
_on_demand_queue_evt = threading.Event()

_web_assets_cache = {"entries": [], "fetched_at": 0.0, "last_attempt": 0.0}
_web_assets_lock = threading.RLock()


def _maybe_start_tf_background(api_symbol):
    """Fire-and-forget trigger: once M1 for this asset is chart-ready, enqueue
    the default background 5S (1 day) + 5M loads for any timeframe that was
    never scheduled. Safe to call on every tick.
    v12.1: per-timeframe scheduling -- a depth requested earlier from the
    chart page (/api/tf-load) is never overwritten or duplicated here."""
    sym = (api_symbol or "").strip()
    if not sym:
        return
    if PERIOD_SECONDS != 60:
        return                      # multi-tf background is an M1-run feature
    if ASYNC_LOOP is None or ASYNC_LOOP.is_closed() or CLIENT is None:
        return
    with _TF_BG_LOCK:
        st = _TF_BG_STATE.setdefault(sym, {})
        pending = []
        for tf_sec in TF_ACTIVE_SECONDS:
            if tf_sec == PERIOD_SECONDS:
                continue
            sub = st.get(str(tf_sec))
            if not sub or not sub.get("status"):
                pending.append(tf_sec)
        if not pending:
            return                  # every tf already scheduled (defaults or web)
    if not _web_pair_validated(_web_pair_name(sym)):
        return                      # M1 not chart-ready yet
    with _TF_BG_LOCK:
        st["requested"] = True
        for tf_sec in pending:
            sub = st.setdefault(str(tf_sec), {})
            if not sub.get("status"):
                sub.update({"status": "queued", "candles": 0})
    if not _ensure_tf_bg_worker():
        with _TF_BG_LOCK:
            for tf_sec in pending:
                sub = st.get(str(tf_sec)) or {}
                if sub.get("status") == "queued":
                    sub.update({"status": "error", "error": "worker unavailable"})
        return
    for tf_sec in pending:
        try:
            _TF_BG_QUEUE.put_nowait((sym, tf_sec))
        except Exception as e:
            _tf_set_state(sym, tf_sec, status="error", error=str(e))
    logmsg(f"[tf:{sym}] M1 chart-ready -> default background load: "
           f"seconds frames 5S/10S/15S/30S ({TF_5S_CANDLES} candles each, the 5S "
           f"own method) + 1m+ frames ({TF_5M_CANDLES} candles each, unified)")


def _web_pair_validated(pair):
    """True when the stored entry for `pair` passed chart validation."""
    with _web_candle_lock:
        entry = _web_candle_store.get(pair)
        if entry is None:
            pl = pair.lower()
            for k, v in _web_candle_store.items():
                if k.lower() == pl:
                    entry = v
                    break
        if not entry:
            return False
        candles = entry.get("candles", [])
        flag = entry.get("validated", None)
        if flag is None:            # legacy entry without the flag: validate now
            ok, _r, _c = _validate_chart_candles(candles)
            return ok
        return bool(flag)



async def _tf_bg_worker_loop():
    """Single background worker: process TF history loads one at a time."""
    global _TF_BG_QUEUE
    _TF_BG_QUEUE = asyncio.Queue()
    _TF_BG_QUEUE_EVT.set()
    while True:
        try:
            job = await _TF_BG_QUEUE.get()
        except asyncio.CancelledError:
            raise
        if not job:
            continue
        # v12.1: jobs are (sym, tf_sec) for the default loads or
        # (sym, tf_sec, days) when the chart page asks for a specific depth.
        # v3.0.17: (sym, tf_sec, None, candles) = طريقة 5S الخاصة — عمق حرفي
        # بالشموع (2000 — أمر المالك) بلا أرضية أيام.
        # v3.0.28: (sym, tf_sec, days, candles, tok) — العنصر الخامس اختياري:
        # رمز قيد المحو (wipe token) — يُسمح بكتابة مخزن الفريم لهذا الطلب فقط
        # بينما القيد نشط (يمنع عودة الشموع القديمة بعد حفظ عمق جديد).
        sym, tf_sec = job[0], int(job[1])
        days = None
        candles = None
        _wipe_tok = ""
        if len(job) > 2:
            try:
                days = float(job[2])
            except (TypeError, ValueError):
                days = None
        if len(job) > 3:
            try:
                candles = int(job[3])
            except (TypeError, ValueError):
                candles = None
        if len(job) > 4:
            try:
                _wipe_tok = str(job[4] or "")
            except Exception:
                _wipe_tok = ""
        try:
            await _load_tf_history(sym, tf_sec, days, candles, _wipe_tok)
        except Exception as e:
            log_exception(f"tf-bg:{sym}:{_tf_label(tf_sec)}", e)
            _tf_set_state(sym, tf_sec, status="error", error=str(e))
        await asyncio.sleep(0.3)


def _ensure_tf_bg_worker():
    """Start the single TF background worker on ASYNC_LOOP (idempotent)."""
    global _TF_BG_WORKER
    if ASYNC_LOOP is None or ASYNC_LOOP.is_closed():
        return False
    w = _TF_BG_WORKER
    if w is not None and not w.done():
        return True
    try:
        _TF_BG_QUEUE_EVT.clear()
        _TF_BG_WORKER = asyncio.run_coroutine_threadsafe(_tf_bg_worker_loop(), ASYNC_LOOP)
        return _TF_BG_QUEUE_EVT.wait(3.0)
    except Exception:
        return False


async def realtime_stream(asset: Asset):
    internal = asset.api_symbol
    try:
        # ===== EVENT-DRIVEN FIX =====
        # :
        # while CONNECTION_ALIVE and CLIENT is None: await asyncio.sleep(0.5)
        # timeout 200ms .
        try:
            await wait_until(
                lambda: not (CONNECTION_ALIVE and CLIENT is None),
                timeout=10.0,
                poll_interval=0.2,
            )
        except asyncio.TimeoutError:
            pass
        if not CONNECTION_ALIVE or CLIENT is None:
            asset.streaming = False
            return
        # For sub-minute timeframes, subscribe to period=1 (1s candles, always supported)
        # _align_time then buckets ticks into PERIOD_SECONDS (5s, 10s, 15s, 30s)
        #
        # v8.10: when M1_USE_1S_BRIDGE is True (which includes both TEST MODE
        # and the full flow), FORCE stream_period=1 even though PERIOD_SECONDS
        # == 60. This subscribes to 1s ticks (NOT 1m snapshots), so the server
        # doesn't send the 199-candle initial 1m burst. The 1s ticks are
        # bucketed into 1m candles by update_candle via _align_time, updating
        # the last candle for live price every second.
        if PERIOD_SECONDS == 60 and M1_USE_1S_BRIDGE:
            stream_period = 1  # 1s ticks, aggregate to 1m locally
        else:
            stream_period = 1 if PERIOD_SECONDS < 60 else PERIOD_SECONDS
        await CLIENT.start_candles_stream(internal, stream_period)
        await asyncio.sleep(0.3)  # reduced from 1.5s to minimize gap with historical fetch
        asset.streaming = True
        # ===== FIX 12: MT4_WRITER.sync_state 1000 =====
        # : MT4_WRITER.update_candle sync_state
        # => ~19 (1KB) 1000 (44KB)
        # : asset.candles (1000 ) sync_state[derived_symbol]
        # realtime_stream update_candle
        # sync_state 1000 .
        if asset.candles and asset.symbol not in MT4_WRITER.sync_state:
            MT4_WRITER.sync_state[asset.symbol] = {
                'period': PERIOD,
                'candles': list(asset.candles),  # 1000
                'last_write': 0,
                'last_price': float(asset.candles[-1]['close']) if asset.candles else 0.0,
            }
    except Exception as e:
        logmsg(f"[stream:{internal}] failed to start stream: {e}")
        asset.streaming = False
        return
    consecutive_errors = 0
    while CONNECTION_ALIVE:
        try:
            if CLIENT is None or not getattr(getattr(CLIENT, 'api', None), 'state', None) or getattr(CLIENT.api.state, 'status', None) != 1:
                # ===== EVENT-DRIVEN FIX =====
                # await asyncio.sleep(1) — polling (200ms)
                await asyncio.sleep(0.2)
                continue
            # v3.0.17 (fix 2, أمر المالك): قراءة كل طابور التيكات — لا آخر
            # تيك فقط. كانت realtime_candles تحتفظ بآخر صف فتضيع قمم/قيعان
            # وصلت أثناء انشغال الحلقة (جلب 41 أصلًا/مراقبات)، والصفوف
            # الإضافية في نفس الرسالة كانت تُهمل بالكامل
            ticks = []
            if hasattr(CLIENT, 'api') and CLIENT.api:
                buf = CLIENT.api.tick_buffers.get(internal)
                while buf:
                    try:
                        ticks.append(buf.popleft())
                    except IndexError:
                        break
            if ticks:
                consecutive_errors = 0
            for candle in ticks:
                if not candle:
                    continue
                if isinstance(candle, list) and len(candle) >= 3:
                    ts, price = int(candle[1]), float(candle[2])
                elif isinstance(candle, dict):
                    ts = int(candle.get("time", candle.get("timestamp", time.time())))
                    price = float(candle.get("price", candle.get("close", 0)))
                else:
                    continue
                if price > 0 and ts > 0:
                    # FIX L5: _align_time ( tz_offset) asset.candles
                    # sync_state HST. (ts // 60 * 60)
                    # tz_offset => 1+ HST.
                    aligned_time = _align_time(ts)
                    # v3.0.18 (أمر المالك: «حركة غريبة جدا في الشمعة الحية»):
                    # التيك الأقدم من نافذة آخر شمعة يُتجاهل بالكامل — كان
                    # السقوط إلى تحديث السعر/الدفع للصفحة/الـ HST يستمر، فمع
                    # تصريف دفعات التيكات (اندفاعة الاشتراك أو انشغال الحلقة)
                    # يمشي السعر الحي إلى الخلف ويتحرك بشكل غريب
                    if asset.candles and aligned_time < asset.candles[-1]['time']:
                        continue    # tick for a closed window — skip entirely
                    # ===== FIX 10: MT4_WRITER.update_candle asset.mark_dirty =====
                    # HST MT4Writer.write_to_file ( )
                    # MT4_WRITER.update_candle sync_state[derived_symbol] + HST 200ms
                    try:
                        MT4_WRITER.update_candle(asset.symbol, PERIOD, {'time': ts, 'price': price})
                    except Exception:
                        pass
                    # asset.candles ( )
                    # FIX STALE-CANDLE v2: same logic as update_candle
                    _is_new_candle = False
                    if asset.candles:
                        last_candle = asset.candles[-1]
                        if last_candle['time'] == aligned_time:
                            last_candle['high'] = max(last_candle['high'], price)
                            last_candle['low'] = min(last_candle['low'], price)
                            last_candle['close'] = price
                        else:
                            # new candle - fill gap with flat candles first
                            _is_new_candle = True
                            period_secs = PERIOD_SECONDS if PERIOD_SECONDS > 0 else 60
                            gap = (aligned_time - last_candle['time']) // period_secs
                            if gap > 1:
                                last_close = last_candle['close']
                                fill_time = last_candle['time'] + period_secs
                                while fill_time < aligned_time:
                                    asset.candles.append({
                                        'time': fill_time,
                                        'open': last_close, 'high': last_close,
                                        'low': last_close, 'close': last_close, 'volume': 0,
                                    })
                                    fill_time += period_secs
                            asset.candles.append({'time': aligned_time, 'open': price, 'high': price, 'low': price, 'close': price, 'volume': 1})
                    else:
                        _is_new_candle = True
                        asset.candles.append({'time': aligned_time, 'open': price, 'high': price, 'low': price, 'close': price, 'volume': 1})
                    if len(asset.candles) > INITIAL_CANDLES: asset.candles = asset.candles[-INITIAL_CANDLES:]
                    # FIX G: ( )
                    if asset.price != price:
                        asset.previous_price = asset.price
                    asset.price = price
                    asset.updates += 1
                    asset.last_update_time = time.time()
                    # v9.0: Update web dashboard on every live tick.
                    # - Default path (full_resync=False): O(1) tick cache update.
                    #   This is what the chart polls at 50ms — extremely fast.
                    # - On new candle close (full_resync=True): refreshes the full
                    #   candle list so the chart sees the new bar.
                    try:
                        _web_update_asset(asset, full_resync=_is_new_candle)
                    except Exception:
                        pass
                    # v12.0: once M1 is chart-ready, kick the background 5S/5M
                    # loads (guarded, fires once per asset), then feed the
                    # builders with this tick so 5S/5M stay live.
                    try:
                        _maybe_start_tf_background(internal)
                        _tf_stream_tick(internal, ts, price, _is_new_candle)
                    except Exception:
                        pass
                    # asset.mark_dirty() — MT4_WRITER.update_candle
            await asyncio.sleep(STREAM_POLL_INTERVAL)
        except asyncio.CancelledError:
            asset.streaming = False
            raise
        except asyncio.TimeoutError: continue
        except Exception as e:
            consecutive_errors += 1
            if consecutive_errors >= 10:
                logmsg(f"[stream:{internal}] too many consecutive errors, stopping stream")
                asset.streaming = False
                return
            # ===== EVENT-DRIVEN FIX =====
            # await asyncio.sleep(1) — polling (200ms)
            await asyncio.sleep(0.2)
    asset.streaming = False


# ===== FIX B: (> ) =====
# : " ".
# auto_reconnect
# LONG_DISCONNECT_THRESHOLD. 1000
# HST streams —
# .


async def subsecond_stream(asset: Asset):
    """Dedicated stream for subsecond timeframes (5s/10s/15s/30s).

    - Subscribes to realtime ticks (same WS subscription as normal)
    - Polls realtime_candles[asset] for tick data
    - Aggregates ticks into subsecond candle windows
    - Writes HST directly (bypasses MT4_WRITER.sync_state entirely)
    - Keeps last SUBSECOND_MAX_CANDLES (200) candles
    - NO gap filler, NO history fetch
    """
    internal = asset.api_symbol
    try:
        try:
            await wait_until(
                lambda: not (CONNECTION_ALIVE and CLIENT is None),
                timeout=10.0,
                poll_interval=0.2,
            )
        except asyncio.TimeoutError:
            pass
        if not CONNECTION_ALIVE or CLIENT is None:
            asset.streaming = False
            return
        # Subscribe to realtime 1-second ticks (period=1, always supported)
        # We aggregate locally into subsecond windows
        await CLIENT.start_candles_stream(internal, 1)
        await asyncio.sleep(0.5)
        asset.streaming = True
        asset.candles = []
        # Write empty HST immediately so MT4 can open the chart
        _subsecond_write_hst(asset.symbol, [{'time': _subsecond_align(int(time.time())), 'open': 0, 'high': 0, 'low': 0, 'close': 0, 'volume': 0}])
        last_write = time.time()
        # Fetch historical subsecond candles in the BACKGROUND using create_task
        # (run_coroutine_threadsafe doesn't work from inside the same loop)
        display_name = pretty_asset_name(internal)
        async def _background_history_fetch():
            try:
                historical = await asyncio.wait_for(fetch_subsecond_history(asset), timeout=_subsecond_fetch_timeout())
                if historical and len(historical) > 0:
                    # Merge: keep historical candles older than any tick-collected candles
                    if asset.candles:
                        oldest_tick_time = asset.candles[0]['time']
                        historical_to_keep = [c for c in historical if c['time'] < oldest_tick_time]
                        asset.candles = historical_to_keep + asset.candles
                    else:
                        asset.candles = historical
                    asset.candles = asset.candles[-SUBSECOND_MAX_CANDLES:]
                    if asset.candles and asset.price == 0:
                        asset.price = asset.candles[-1]['close']
                    # Write HST with merged data
                    _subsecond_write_hst(asset.symbol, asset.candles)
                    logmsg(f"[substream:{internal}] {len(historical)} history candles loaded + ticks active")
                else:
                    logmsg(f"[substream:{internal}] no history (ticks only)")
            except asyncio.TimeoutError:
                logmsg(f"[substream:{internal}] history fetch timeout (ticks only)")
            except Exception as e:
                logmsg(f"[substream:{internal}] background history fetch failed: {e}")
        # Schedule on the same loop — keep a strong reference to avoid GC
        _task = asyncio.create_task(_background_history_fetch())
        # Store on asset to prevent garbage collection
        if not hasattr(asset, '_bg_tasks'):
            asset._bg_tasks = set()
        asset._bg_tasks.add(_task)
        _task.add_done_callback(asset._bg_tasks.discard)
    except Exception as e:
        logmsg(f"[substream:{internal}] failed to start: {e}")
        asset.streaming = False
        return
    consecutive_errors = 0
    while CONNECTION_ALIVE:
        try:
            if CLIENT is None or not getattr(getattr(CLIENT, 'api', None), 'state', None) or getattr(CLIENT.api.state, 'status', None) != 1:
                await asyncio.sleep(0.2)
                continue
            # v3.0.17 (fix 2, أمر المالك): تفريغ كل طابور التيكات — نفس إصلاح
            # realtime_stream (لا آخر تيك فقط، ولا إهمال للصفوف الإضافية)
            ticks = []
            if hasattr(CLIENT, 'api') and CLIENT.api:
                buf = CLIENT.api.tick_buffers.get(internal)
                while buf:
                    try:
                        ticks.append(buf.popleft())
                    except IndexError:
                        break
            if ticks:
                consecutive_errors = 0
            for candle in ticks:
                if not candle:
                    continue
                if isinstance(candle, list) and len(candle) >= 3:
                    ts, price = int(candle[1]), float(candle[2])
                elif isinstance(candle, dict):
                    ts = int(candle.get("time", candle.get("timestamp", time.time())))
                    price = float(candle.get("price", candle.get("close", 0)))
                else:
                    continue
                if price > 0 and ts > 0:
                    # Align to subsecond window
                    window_start = _subsecond_align(ts)
                    # v3.0.18: تيك قديم = تجاهل كامل (نفس إصلاح realtime_stream —
                    # لا تحديث سعر ولا دفع للصفحة ولا كتابة HST بعد الآن)
                    if asset.candles and window_start < asset.candles[-1]['time']:
                        continue    # stale tick — skip entirely
                    if asset.candles:
                        last_candle = asset.candles[-1]
                        if window_start == last_candle['time']:
                            # update current candle
                            last_candle['high'] = max(last_candle['high'], price)
                            last_candle['low'] = min(last_candle['low'], price)
                            last_candle['close'] = price
                            last_candle['volume'] += 1
                        else:
                            # new window — append
                            asset.candles.append({
                                'time': window_start, 'open': price, 'high': price,
                                'low': price, 'close': price, 'volume': 1
                            })
                    else:
                        asset.candles.append({
                            'time': window_start, 'open': price, 'high': price,
                            'low': price, 'close': price, 'volume': 1
                        })
                    # keep last SUBSECOND_MAX_CANDLES
                    if len(asset.candles) > SUBSECOND_MAX_CANDLES:
                        asset.candles = asset.candles[-SUBSECOND_MAX_CANDLES:]
                    # update price display
                    if asset.price != price:
                        asset.previous_price = asset.price
                    asset.price = price
                    asset.updates += 1
                    asset.last_update_time = time.time()
                    # write HST every 0.5s
                    now = time.time()
                    if now - last_write > 0.5:
                        _subsecond_write_hst(asset.symbol, asset.candles)
                        last_write = now
            await asyncio.sleep(STREAM_POLL_INTERVAL)
        except asyncio.CancelledError:
            asset.streaming = False
            raise
        except asyncio.TimeoutError:
            continue
        except Exception as e:
            consecutive_errors += 1
            if consecutive_errors >= 10:
                logmsg(f"[substream:{internal}] too many consecutive errors, stopping")
                asset.streaming = False
                return
            await asyncio.sleep(0.2)
    asset.streaming = False


# ==============================================================================
# SUBSECOND STREAM — separate system for 5s/10s/15s/30s timeframes
# Does NOT use fetch_candles_with_retry, MT4_WRITER.update_candle, or mt4_gap_filler.
# Aggregates realtime ticks into subsecond candles and writes HST directly.
# ==============================================================================

def _subsecond_align(ts: int) -> int:
    """Align timestamp to subsecond window boundary (with TZ offset for consistency)."""
    tz = _get_tz_offset()
    return ((int(ts) + tz) // SUBSECOND_SECONDS) * SUBSECOND_SECONDS



async def keepalive_loop():
    # ===== FIX 7: keepalive (5s) + =====
    # : " ".
    # : keepalive_loop
    # `await asyncio.sleep(KEEPALIVE_PING_INTERVAL)` .
    # : `asyncio.sleep` (0.5s) .
    # keepalive .
    tick_count = 0
    last_ping_at = 0.0
    while True:
        await asyncio.sleep(0.5)  # 500ms ()
        now = time.time()
        # : ping
        if now - last_ping_at < KEEPALIVE_PING_INTERVAL:
            continue
        last_ping_at = now
        if not CONNECTION_ALIVE or CLIENT is None or CLIENT.api is None: continue
        try:
            # 1) engine.io ping ( Socket.IO EIO=3) —
            CLIENT.api.send_websocket_request("2", no_force_send=False)
            # 2) application-level tick —
            CLIENT.api.send_websocket_request('42["tick"]', no_force_send=False)
            # 3)
            if tick_count % 3 == 0:
                CLIENT.api.send_websocket_request('42["instruments/get"]', no_force_send=False)
            tick_count += 1
        except Exception:
            pass


async def stale_message_watchdog():
    # ===== FIX: watchdog + =====
    # WS STALE_MESSAGE_TIMEOUT (45s)
    # .
    # latency ~25s <5s.
    # FIX B: auto_reconnect
    # (> ) —
    # .
    global CONNECTION_ALIVE, LAST_CONNECTION_DROP_TIME
    while True:
        await asyncio.sleep(STALE_WATCHDOG_INTERVAL)
        if not CONNECTION_ALIVE or CLIENT is None or CLIENT.api is None:
            continue
        try:
            silent_for = time.time() - CLIENT.api.last_message_at
            if silent_for > STALE_MESSAGE_TIMEOUT:
                logmsg(
                    f"[stale_watchdog] no messages for {silent_for:.1f}s "
                    f"(>{STALE_MESSAGE_TIMEOUT}s); recycling connection."
                )
                # ===== FIX B: =====
                # LONG_DISCONNECT_THRESHOLD (1h)
                # .
                if LAST_CONNECTION_DROP_TIME == 0:
                    LAST_CONNECTION_DROP_TIME = time.time()
                    logmsg(f"[stale_watchdog] drop time recorded at {LAST_CONNECTION_DROP_TIME:.0f}")
                CONNECTION_ALIVE = False
                # WS close frame on_close
                try:
                    if CLIENT.api.websocket_client and CLIENT.api.websocket_client.wss:
                        CLIENT.api.websocket_client.wss.close()
                except Exception:
                    pass
                # auto_reconnect
        except Exception as e:
            logmsg(f"[stale_watchdog] error: {e}")



async def health_monitor():
    global LAST_HEALTH_CHECK, CONNECTION_ALIVE
    consecutive_dead_checks = 0
    while True:
        await asyncio.sleep(HEALTH_CHECK_INTERVAL)
        now = time.time()
        LAST_HEALTH_CHECK = now
        if not CONNECTION_ALIVE or CLIENT is None:
            consecutive_dead_checks = 0
            continue
        is_dead = False
        dead_reason = ""
        stale_count = sum(1 for a in ALL_STREAMING_ASSETS if a.updates > 0 and (now - a.last_update_time) > STALE_DATA_TIMEOUT)
        if stale_count > len(ALL_STREAMING_ASSETS) * STALE_RATIO_TRIGGER:
            is_dead = True
            dead_reason = f"stale ratio {stale_count}/{len(ALL_STREAMING_ASSETS)} exceeded {STALE_RATIO_TRIGGER}"
        if is_dead:
            logmsg(f"[health_monitor] marking connection DEAD: {dead_reason}")
            CONNECTION_ALIVE = False
            consecutive_dead_checks = 0


async def auto_reconnect():
    # ===== FIX B: + =====
    # : " ".
    # ( stale_message_watchdog )
    # LONG_DISCONNECT_THRESHOLD (1h).
    # 1000 .
    # FIX K: QX_HOST
    global CLIENT, CONNECTION_ALIVE, RECONNECTING, LAST_CONNECTION_DROP_TIME, QX_HOST
    consecutive_failures = 0
    while True:
        await asyncio.sleep(RECONNECT_CHECK_INTERVAL)
        # v3.0.90: بعد الخروج (علم القتل) لا إعادة اتصال تلقائية إطلاقًا —
        # الجلسة انتهت والعودة تكون فقط بدخول جديد من واجهة التطبيق
        if _ENGINE_KILL.is_set():
            continue
        # ===== FIX B: ( ) =====
        # stale_message_watchdog
        # (on_close on_error connect_quotex ).
        # .
        if not CONNECTION_ALIVE and LAST_CONNECTION_DROP_TIME == 0:
            LAST_CONNECTION_DROP_TIME = time.time()
            logmsg(f"[reconnect] connection loss detected at {LAST_CONNECTION_DROP_TIME:.0f}; "
                   f"will re-fetch all candles if outage exceeds {LONG_DISCONNECT_THRESHOLD}s")
        if CONNECTION_ALIVE or RECONNECTING:
            consecutive_failures = 0
            continue
        RECONNECTING = True
        try:
            email = session_manager.get_saved_email()
            # ===== FIX: try RECONNECTING =====
            # : `if not (email and PASSWORD): continue`
            # => try RECONNECTING = True =>
            # => !
            if not (email and PASSWORD):
                # RECONNECTING
                RECONNECTING = False
                continue
            delay = 0 if consecutive_failures == 0 else min(RECONNECT_BASE_DELAY * (2 ** (consecutive_failures - 1)), RECONNECT_MAX_DELAY)
            if delay > 0:
                logmsg(f"[reconnect] connection lost, retrying in {delay:.0f}s...")
                await asyncio.sleep(delay)
            else:
                logmsg("[reconnect] connection lost, reconnecting immediately...")
            success = await connect_quotex(email, PASSWORD, force_fresh=True, max_attempts=1)
            if success:
                logmsg("[reconnect] reconnect successful, restarting streams...")
                consecutive_failures = 0
                # ===== FIX 7: auto-throttle ( ) =====
                # ===== FIX: last_message_at =====
                # stale_watchdog .
                if CLIENT is not None and CLIENT.api is not None:
                    CLIENT.api.last_message_at = time.time()
                # ===== FIX B: =====
                drop_duration = 0.0
                should_refetch_all = False
                if LAST_CONNECTION_DROP_TIME > 0:
                    drop_duration = time.time() - LAST_CONNECTION_DROP_TIME
                    if drop_duration > LONG_DISCONNECT_THRESHOLD:
                        should_refetch_all = True
                        logmsg(
                            f"[reconnect] LONG disconnect detected: {drop_duration/60:.1f} min "
                            f"> {LONG_DISCONNECT_THRESHOLD/60:.0f} min threshold — "
                            f"will re-fetch ALL candles from scratch"
                        )

                LAST_CONNECTION_DROP_TIME = 0
                if should_refetch_all:
                    # streams
                    try:
                        asyncio.run_coroutine_threadsafe(refetch_all_candles(), ASYNC_LOOP)
                    except Exception as e:
                        logmsg(f"[reconnect] failed to schedule full re-fetch: {e}")
                        # fallback: streams
                        for asset in ALL_STREAMING_ASSETS:
                            try:
                                if asset.stream_task and not asset.stream_task.done():
                                    asset.stream_task.cancel()
                                asset.streaming = False
                                asset.stream_task = asyncio.run_coroutine_threadsafe(subsecond_stream(asset) if IS_SUBSECOND else realtime_stream(asset), ASYNC_LOOP)
                                await asyncio.sleep(0.05)
                            except Exception as e2:
                                logmsg(f"[reconnect] failed to restart stream for {asset.symbol}: {e2}")
                else:
                    # (< ) — streams
                    if drop_duration > 0:
                        logmsg(f"[reconnect] short disconnect ({drop_duration:.1f}s) — restarting streams only")
                    for asset in ALL_STREAMING_ASSETS:
                        try:
                            if asset.stream_task and not asset.stream_task.done():
                                asset.stream_task.cancel()
                            asset.streaming = False
                            asset.stream_task = asyncio.run_coroutine_threadsafe(subsecond_stream(asset) if IS_SUBSECOND else realtime_stream(asset), ASYNC_LOOP)
                            await asyncio.sleep(0.05)
                        except Exception as e:
                            logmsg(f"[reconnect] failed to restart stream for {asset.symbol}: {e}")
            else:
                consecutive_failures += 1
        except Exception as e:
            logmsg(f"[reconnect] unexpected error: {e}")
            consecutive_failures += 1
        finally:
            RECONNECTING = False


# ===== FIX B: (> ) =====
# : " ".
# auto_reconnect
# LONG_DISCONNECT_THRESHOLD. 1000
# HST streams —
# .
async def refetch_all_candles():
    """ .

 :
 1. streams caches 
 2. sync_state MT4_WRITER ( HST)
 3. fetch_candles_with_retry ( 1000 )
 4. realtime_stream 
 5. mt4_gap_filler 
 """
    if not ALL_STREAMING_ASSETS:
        logmsg("[refetch_all] no assets to re-fetch")
        return
    print(f"\n{Colors.CYAN}{'═'*60}{Colors.RESET}")
    print(f"{Colors.BOLD}  FULL RE-FETCH: long disconnect detected — refreshing all candles{Colors.RESET}")
    print(f"  • Assets: {len(ALL_STREAMING_ASSETS)}")
    print(f"  • Target per asset: {INITIAL_CANDLES} candles")
    print(f"{Colors.CYAN}{'═'*60}{Colors.RESET}")
    # 1) streams
    for asset in ALL_STREAMING_ASSETS:
        try:
            if asset.stream_task and not asset.stream_task.done():
                asset.stream_task.cancel()
        except Exception:
            pass
        asset.streaming = False
        asset.stream_task = None
        asset.candles = []
        asset.last_saved_close = 0.0
        asset.last_saved_candle_time = 0
        asset.last_saved_candle_count = 0
        asset.dirty = True
        asset._gap_filled = False
        asset.updates = 0
        asset.last_update_time = 0
        # sync_state MT4_WRITER
        if asset.symbol in MT4_WRITER.sync_state:
            try: del MT4_WRITER.sync_state[asset.symbol]
            except Exception: pass
        if asset.symbol in MT4_WRITER._gap_filled:
            MT4_WRITER._gap_filled[asset.symbol] = False
        # Clear the SQLite-side gap_state flag too so fill_gap_once will run
        # again for this asset after the full re-fetch.
        try:
            MT4_WRITER.candle_store.clear_symbol(asset.symbol)
        except Exception:
            pass
    # 2)
    total_loaded = 0
    total_assets = len(ALL_STREAMING_ASSETS)
    consecutive_disconnects = 0
    for idx, asset in enumerate(ALL_STREAMING_ASSETS, 1):

        if not CONNECTION_ALIVE or CLIENT is None or CLIENT.api is None:
            logmsg(f"[refetch_all] connection lost again at asset {idx}/{total_assets}; aborting re-fetch")
            break
        display = pretty_asset_name(asset.api_symbol)
        start_time = time.time()
        if IS_SUBSECOND:
            # Subsecond mode: no history to re-fetch, just restart stream
            print(f"\r{Colors.CLEAR_LINE}  {Colors.CYAN}{display:<25}{Colors.RESET} {Colors.CYAN}subsecond — no history to refetch{Colors.RESET}")
        else:
            try:
                candles_count, attempts = await fetch_candles_with_retry(
                    asset, max_retries=MAX_FETCH_RETRIES, idx=idx, total=total_assets
                )
                elapsed = time.time() - start_time
                if candles_count >= MIN_CANDLES_THRESHOLD:
                    total_loaded += candles_count
                    consecutive_disconnects = 0
                    attempts_str = "" if attempts == 1 else f" ({attempts} attempts)"
                    print(f"\r{Colors.CLEAR_LINE}  {Colors.CYAN}{display:<25}{Colors.RESET} {Colors.GREEN}{candles_count} candles in {elapsed:.1f}s{attempts_str}{Colors.RESET}")
                else:
                    print(f"\r{Colors.CLEAR_LINE}  {Colors.CYAN}{display:<25}{Colors.RESET} {Colors.RED}Only {candles_count} candles{Colors.RESET}")
            except Exception as e:
                print(f"\r{Colors.CLEAR_LINE}  {Colors.CYAN}{display:<25}{Colors.RESET} {Colors.RED}Error: {str(e)[:30]}{Colors.RESET}")
                if "Connection" in str(e) or "closed" in str(e).lower():
                    consecutive_disconnects += 1
                    if consecutive_disconnects >= MAX_RECONNECTS_DURING_FETCH:
                        logmsg(f"[refetch_all] too many disconnects ({consecutive_disconnects}); aborting")
                        break
        # 3) restart stream
        try:
            asset.stream_task = asyncio.run_coroutine_threadsafe(subsecond_stream(asset) if IS_SUBSECOND else realtime_stream(asset), ASYNC_LOOP)
        except Exception as e:
            logmsg(f"[refetch_all] failed to restart stream for {asset.symbol}: {e}")
        await asyncio.sleep(FETCH_ASSET_DELAY)
    # 4)
    if CONNECTION_ALIVE and CLIENT is not None and CLIENT.api is not None:
        try:
            asyncio.run_coroutine_threadsafe(mt4_gap_filler(), ASYNC_LOOP)
        except Exception as e:
            logmsg(f"[refetch_all] failed to schedule gap filler: {e}")
    print(f"{Colors.CYAN}{'═'*60}{Colors.RESET}")
    print(f"{Colors.GREEN}  Full re-fetch complete: {total_loaded} candles across {total_assets} assets{Colors.RESET}")
    print(f"{Colors.CYAN}{'═'*60}{Colors.RESET}\n")

# ==============================================================================
# SECTION 9: MT4 SYNC ENGINE ( — )
# ==============================================================================

# ------------------------------------------------------------------------------
# CandleStore: SQLite-backed persistent candle storage.
# ------------------------------------------------------------------------------
# Why SQLite instead of JSON files:
#   - JSON is slow: full file rewrite on every save, full file load on every
#     read, no indexing. For ~1000 candles per asset across many assets this
#     wastes I/O and risks corruption if the process is killed mid-write.
#   - SQLite is transactional, atomic, indexed by (symbol, time), and
#     supports efficient range queries ("give me all candles for symbol X
#     from time A to time B") without loading the whole table into memory.
#   - Concurrent reads + a single writer are safe out of the box.
#
# Schema:
#   candles(symbol TEXT, time INTEGER, open REAL, high REAL, low REAL,
#           close REAL, volume INTEGER, PRIMARY KEY(symbol, time))
#   gap_state(symbol TEXT PRIMARY KEY, filled INTEGER, last_fill_at REAL)
#       - 'filled' is 0/1 and tracks whether fill_gap_once has already
#         succeeded for this asset. Once it is 1, MT4Writer.fill_gap_once
#         stops touching closed candles for this asset entirely.
# ------------------------------------------------------------------------------
import sqlite3 as _sqlite3
import threading as _threading



async def connect_quotex(email, password, force_fresh=False, max_attempts=3):
    global CLIENT, CONNECTION_ALIVE, EMAIL, PASSWORD
    EMAIL, PASSWORD = email, password
    # v3.0.90 (الخروج يقتل جميع العمليات): محاولة دخول بدأت قبل الخروج — لا جلسة
    # جديدة بعده مهما كان توقيتها؛ والعلم يُفحص قبل كل محاولة وبعد كل نجاح
    if _ENGINE_KILL.is_set():
        EMAIL, PASSWORD = None, None
        return False
    for attempt in range(1, max_attempts + 1):
        try:
            if CLIENT:
                try:
                    close_task = asyncio.create_task(CLIENT.close())
                    await asyncio.wait([close_task], timeout=3.0)
                except Exception: pass
                finally: CLIENT = None
            await asyncio.sleep(0.3)
            if force_fresh or attempt > 1:
                session_manager.delete_session_file()
                session_manager.delete_browser_dir()
            # FIX K: QX_HOST ( )
            CLIENT = Quotex(email=email, password=password, host=QX_HOST, lang="en")
            with suppress_terminal_output():
                check, reason = await CLIENT.connect()
            if check and _ENGINE_KILL.is_set():
                # v3.0.90: الخروج وقع أثناء الاتصال — أغلق الجلسة فورًا ولا تسجلها
                try: await CLIENT.close()
                except Exception: pass
                try: CLIENT = None
                except Exception: pass
                CONNECTION_ALIVE = False
                EMAIL, PASSWORD = None, None
                try:
                    with _web_candle_lock:
                        _web_candle_store.clear()
                        _web_latest_tick.clear()
                        _web_tf_store.clear()
                        _web_tf_tick.clear()
                except Exception:
                    pass
                return False
            if check:
                try:
                    await CLIENT.change_account("PRACTICE")
                    await asyncio.sleep(0.5)
                except Exception: pass
                try: await CLIENT.get_all_assets()
                except Exception: pass
                CONNECTION_ALIVE = True
                # FIX K:
                session_manager.record_success(email, host=QX_HOST)
                return True
            else:
                error_msg = str(reason) if reason else "Unknown error"
                session_manager.record_failure(error_msg)
        except Exception as e:
            error_msg = str(e)[:200]
            session_manager.record_failure(error_msg)
            try:
                with _login_lock:
                    _login_state["error"] = error_msg
            except Exception:
                pass
            if attempt < max_attempts: await asyncio.sleep(5 * attempt)
    CONNECTION_ALIVE = False
    try:
        if not _login_state.get("error"):
            with _login_lock:
                _login_state["error"] = str(reason) if 'reason' in dir() and reason else "connection failed"
    except Exception:
        pass
    return False


def _instruments_snapshot():
    if CLIENT is None or CLIENT.api is None:
        return []
    out = []
    for i in (CLIENT.api.instruments or []):
        try:
            if not isinstance(i, (list, tuple)) or len(i) < 6:
                continue
            out.append({
                "asset": str(i[1]),
                "name": str(i[2]).replace("\n", " ").strip(),
                "payout": i[5],
                "open": bool(i[14]) if len(i) > 14 else None,
                "turbo_payout": i[18] if len(i) > 18 else None,
            })
        except Exception:
            continue
    return out

# ==============================================================================
# SECTION 18: ON-DEMAND ASSET LOADER (click a pair in the browser -> same load)
# ==============================================================================
_on_demand_state = {}
_on_demand_lock = threading.RLock()
_ON_DEMAND_MAX = 30
_on_demand_queue = None
_on_demand_worker = None
_on_demand_queue_evt = threading.Event()


def _od_set_state(sym, **kw):
    with _on_demand_lock:
        st = _on_demand_state.setdefault(sym, {})
        st.update(kw)
        return st



async def _on_demand_worker_loop():
    """Single worker: process on-demand asset loads one at a time."""
    global _on_demand_queue
    _on_demand_queue = asyncio.Queue()
    _on_demand_queue_evt.set()
    while True:
        try:
            sym = await _on_demand_queue.get()
        except asyncio.CancelledError:
            raise
        if not sym:
            continue
        try:
            await _load_on_demand_asset(sym)
        except Exception as e:
            log_exception("_on_demand_worker", e)
            _od_set_state(sym, status="error", error=str(e))
        await asyncio.sleep(0.3)


def _ensure_on_demand_worker():
    """Start the single on-demand worker on ASYNC_LOOP (idempotent)."""
    global _on_demand_worker
    if ASYNC_LOOP is None or ASYNC_LOOP.is_closed():
        return False
    w = _on_demand_worker
    if w is not None and not w.done():
        return True
    try:
        _on_demand_queue_evt.clear()
        _on_demand_worker = asyncio.run_coroutine_threadsafe(_on_demand_worker_loop(), ASYNC_LOOP)
        return _on_demand_queue_evt.wait(3.0)
    except Exception:
        return False



def _request_on_demand_asset(api_symbol):
    """Called from Flask threads: queue an asset for the same-as-default load."""
    sym = (api_symbol or "").strip()
    if not sym:
        return {"status": "ERROR", "error": "empty asset code"}
    if ASYNC_LOOP is None or ASYNC_LOOP.is_closed():
        return {"status": "ERROR", "error": "engine not ready (not connected yet)"}
    with _on_demand_lock:
        st = _on_demand_state.get(sym)
        if st is not None and st.get("status") in ("queued", "loading"):
            st["last_requested"] = time.time()
            return {"status": st.get("status"), "asset": sym}
        if sym not in _on_demand_state and len(_on_demand_state) >= _ON_DEMAND_MAX:
            return {"status": "ERROR",
                    "error": f"on-demand cache full ({_ON_DEMAND_MAX} assets) -- restart the bot to clear"}
        _od_set_state(sym, status="queued", started=time.time(),
                      last_requested=time.time(), error=None, asset=None, candles=0)
    if not _ensure_on_demand_worker():
        _od_set_state(sym, status="error", error="engine not ready")
        return {"status": "ERROR", "error": "engine not ready (event loop unavailable)"}
    try:
        asyncio.run_coroutine_threadsafe(_on_demand_enqueue(sym), ASYNC_LOOP).result(timeout=5)
    except Exception as e:
        _od_set_state(sym, status="error", error=str(e))
        return {"status": "ERROR", "error": str(e)}
    return {"status": "queued", "asset": sym}



async def _on_demand_enqueue(sym):
    await _on_demand_queue.put(sym)


async def _resync_asset(asset):
    _web_update_asset(asset, full_resync=True)
    _maybe_start_tf_background(asset.api_symbol)


async def _load_on_demand_asset(api_symbol):
    """Load ONE asset exactly like the default asset (same fetch machinery)."""
    sym = (api_symbol or "").strip()
    _od_set_state(sym, status="loading", started=time.time(), error=None)
    logmsg(f"[on-demand:{sym}] loading candles (same engine as default asset)")
    asset = Asset(sym)
    # v3.0.28 — قيد المحو: إن كان هناك حفظ عمق جديد معلّق لهذه العملة (رمز
    # wipe_token في حالة on-demand) فهذا الكائن هو مالك الجلب الجديد — يُسمح
    # لكتابته في مخزن الويب وتُرفع القيد عند أول كتابة له، وكل الكتّاب القدامى
    # (بث العملة القديم / refresher / كاتب MT4) يبقون محجوبين حتى ذلك الحين.
    # الرمز يبقى في الحالة (لا يُستهلك) — أي إعادة محاولة للجلب تحمل الرمز
    # نفسه فتفتح القيد بأول بيانات صحيحة ولو بعد فشل أول محاولة.
    try:
        _st = _on_demand_state.get(sym) or {}
        _wtok = str(_st.get("wipe_token", "") or "")
        if _wtok:
            try:
                asset._badi_wipe_tok = _wtok
            except Exception:
                pass
    except Exception:
        pass
    _od_set_state(sym, asset=asset)
    ALL_STREAMING_ASSETS.append(asset)
    try:
        if IS_SUBSECOND:
            # Same dispatch as the main loop: subsecond_stream schedules its own
            # background history fetch (fetch_subsecond_history).
            asset.stream_task = asyncio.ensure_future(subsecond_stream(asset))
            deadline = time.time() + float(_subsecond_fetch_timeout()) + 5.0
            while time.time() < deadline:
                bg = getattr(asset, "_bg_tasks", None)
                if bg is not None and len(bg) == 0:
                    break
                if len(getattr(asset, "candles", [])) >= SUBSECOND_HISTORY_CANDLES:
                    break
                if not CONNECTION_ALIVE:
                    break
                await asyncio.sleep(0.5)
        else:
            # 1) live stream FIRST (same order as the default asset)
            asset.stream_task = asyncio.ensure_future(realtime_stream(asset))
            await asyncio.sleep(0.1)
            # 2) M1: 1s -> 1m bridge (same as default asset flow)
            _is_m1_bridge = (PERIOD_SECONDS == 60 and M1_USE_1S_BRIDGE and not M1_TEST_1S_ONLY)
            bridge_1m_candles, n_1s = [], 0
            # 3) historical fetch with retry (same as default asset). In M1
            #    bridge mode the internal recent-candle bridge is disabled,
            #    exactly like the main loop does.
            # v11.0: run bridge + historical in PARALLEL (default) -- same
            # speedup as the startup loop (~8s -> ~4s).
            _saved_bridge = BRIDGE_FETCH_ENABLED
            _need_seq_hist = True
            if _is_m1_bridge and M1_PARALLEL_FETCH:
                # v3.0.42 (أمر المالك: «يجب ان يكون كل شيئ سريع»): دفع مبكر —
                # الشموع التاريخية تُدفع للشارت لحظة وصولها ولا انتظار لجسر 1s
                # حتى مهلته M1_BRIDGE_TIMEOUT=30 ثانية، والجسر يندمج لاحقًا في
                # خطوة الدمج نفسها أدناه مع الدفع الثاني (_web_update_asset).
                def _push_od_hist_now():
                    try:
                        if asset.candles:
                            if not asset.price:
                                asset.price = asset.candles[-1]["close"]
                            _web_update_asset(asset, full_resync=True)
                            logmsg(f"[on-demand:{sym}] early push: "
                                   f"{len(asset.candles)} candles on chart (1s bridge still running)")
                    except Exception:
                        pass
                try:
                    bridge_1m_candles, n_1s, _cnt, _att = await _m1_bridge_and_history_parallel(
                        asset, idx=1, total=1, on_hist=_push_od_hist_now)
                    logmsg(f"[on-demand:{sym}] parallel load: {n_1s} 1s -> "
                           f"{len(bridge_1m_candles)} 1m bridge + {_cnt} historical")
                    _need_seq_hist = False
                except Exception as e:
                    logmsg(f"[on-demand:{sym}] parallel load failed -> sequential fallback: {e}")
                    bridge_1m_candles, n_1s = [], 0
            if _need_seq_hist:
                if _is_m1_bridge:
                    try:
                        bridge_1m_candles, n_1s = await fetch_1s_and_aggregate_to_1m(asset, idx=1, total=1)
                    except Exception as e:
                        logmsg(f"[on-demand:{sym}] 1s->1m bridge failed (non-fatal): {e}")
                        bridge_1m_candles = []
                if _is_m1_bridge:
                    globals()["BRIDGE_FETCH_ENABLED"] = False
                try:
                    await fetch_candles_with_retry(asset, max_retries=MAX_FETCH_RETRIES, idx=1, total=1)
                finally:
                    if _is_m1_bridge:
                        globals()["BRIDGE_FETCH_ENABLED"] = _saved_bridge
            # 4) REPLACE/APPEND merge of the newest bridge candles (main-loop logic)
            if bridge_1m_candles and asset.candles:
                bridge_for_merge = bridge_1m_candles[-M1_BRIDGE_REPLACE_COUNT:]
                bridge_by_time = {c["time"]: c for c in bridge_for_merge}
                merged_list = []
                for c in asset.candles:
                    if c["time"] in bridge_by_time:
                        merged_list.append(bridge_by_time.pop(c["time"]))
                    else:
                        merged_list.append(c)
                merged_list.extend(bridge_by_time.values())
                seen, deduped = set(), []
                for c in sorted(merged_list, key=lambda x: x["time"]):
                    if c["time"] not in seen:
                        seen.add(c["time"])
                        deduped.append(c)
                asset.candles = deduped
                logmsg(f"[on-demand:{sym}] merged 1s->1m bridge: {len(bridge_for_merge)} candles (from {n_1s} 1s)")
        if asset.candles:
            asset.price = asset.candles[-1]["close"]
        # 5) full web resync -- the chart page polls /api/candles
        _web_update_asset(asset, full_resync=True)
        n = len(asset.candles)
        # v11.0: "ready" ONLY when the stored candles passed chart validation.
        # If validation failed the chart would otherwise draw the strange
        # partial dataset -- the page stays on the overlay and gets a clear
        # error instead.
        _chart_ok = _web_pair_validated(_web_pair_name(sym))
        if n > 0 and _chart_ok:
            _od_set_state(sym, status="ready", candles=n, error=None)
        elif n > 0:
            _reason = None
            with _web_candle_lock:
                _entry = _web_candle_store.get(_web_pair_name(sym)) or {}
                _reason = _entry.get("validateReason")
            _err = f"candles failed chart verification: {_reason or 'unknown'}"
            _od_set_state(sym, status="error", candles=n, error=_err)
            logmsg(f"[on-demand:{sym}] NOT chart-ready: {_err}")
        else:
            _od_set_state(sym, status="error", candles=0,
                          error="no candles returned (market closed or fetch failed)")
        logmsg(f"[on-demand:{sym}] done: {n} candles "
               f"({'ready' if (n > 0 and _chart_ok) else ('error' if n == 0 else 'verification-failed')})")
    except Exception as e:
        log_exception(f"_load_on_demand_asset:{sym}", e)
        _od_set_state(sym, status="error", error=str(e),
                      candles=len(getattr(asset, "candles", [])))

# == HTML & CSS (same dark theme as ap.py) =====================================
_WEB_SHARED_CSS = """
:root{--bg-primary:#0a0e17;--bg-secondary:#111827;--bg-nav:#0d1117;
      --border:#1f2937;--text:#e5e7eb;--text-dim:#9ca3af;--text-muted:#6b7280;
      --green:#22c55e;--red:#ef4444;--blue:#3b82f6;--accent:#6366f1;}
*{margin:0;padding:0;box-sizing:border-box;}
body{font-family:'Inter',-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;
     background:var(--bg-primary);color:var(--text);min-height:100vh;}
a{color:var(--blue);text-decoration:none;}
a:hover{text-decoration:underline;}
"""

_WEB_HOME_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1.0,maximum-scale=5.0,user-scalable=yes">
<meta name="theme-color" content="#0a0e17">
<title>QXChart MT4 - Live Dashboard</title>
<style>
CSS_HERE
.header{background:var(--bg-nav);border-bottom:1px solid var(--border);
        padding:16px 24px;display:flex;align-items:center;justify-content:space-between;
        position:sticky;top:0;z-index:50;}
.logo{display:flex;align-items:center;gap:12px;}
.logo-icon{width:40px;height:40px;border-radius:12px;
           background:linear-gradient(135deg,#22c55e,#06b6d4);
           display:flex;align-items:center;justify-content:center;
           font-weight:bold;color:#000;font-size:18px;}
.logo h1{font-size:20px;font-weight:700;}
.logo p{font-size:12px;color:var(--text-muted);}
.status-badge{display:flex;align-items:center;gap:8px;
              padding:6px 12px;border-radius:20px;background:rgba(255,255,255,0.05);}
.status-dot{width:8px;height:8px;border-radius:50%;}
.status-dot.live{background:var(--green);animation:pulse 2s infinite;}
.status-dot.offline{background:var(--red);}
@keyframes pulse{0%,100%{opacity:1;}50%{opacity:0.4;}}
.status-text{font-size:12px;color:var(--text-dim);}
.main{max-width:1200px;margin:0 auto;padding:24px;}
.stats-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));
            gap:12px;margin-bottom:24px;}
.stat-card{background:var(--bg-secondary);border:1px solid var(--border);
           border-radius:12px;padding:16px;}
.stat-card .label{font-size:11px;color:var(--text-muted);margin-bottom:4px;}
.stat-card .value{font-size:24px;font-weight:700;}
.stat-card .value.green{color:var(--green);}
.stat-card .value.red{color:var(--red);}
.stat-card .value.blue{color:var(--blue);}
.search-box{position:relative;margin-bottom:8px;}
.search-box input{width:100%;padding:12px 16px 12px 44px;background:var(--bg-secondary);
                  border:1px solid var(--border);border-radius:12px;color:var(--text);
                  font-size:14px;outline:none;transition:border-color 0.2s;}
.search-box input:focus{border-color:var(--blue);}
.search-box svg{position:absolute;left:14px;top:50%;transform:translateY(-50%);
                width:20px;height:20px;color:var(--text-muted);}
.list-meta{font-size:12px;color:var(--text-muted);margin-bottom:16px;}
.assets-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(300px,1fr));gap:12px;}
.asset-card{background:var(--bg-secondary);border:1px solid var(--border);
           border-radius:12px;padding:14px 16px;cursor:pointer;
           transition:all 0.2s;display:flex;align-items:center;justify-content:space-between;
           color:var(--text);}
.asset-card:hover{background:#162032;border-color:rgba(59,130,246,0.5);transform:translateY(-1px);}
.asset-card.live{border-color:rgba(34,197,94,0.45);}
.asset-card.closed{opacity:0.62;}
.asset-left{display:flex;align-items:center;gap:12px;min-width:0;}
.asset-flag{font-size:24px;}
.asset-name{font-weight:600;font-size:15px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;}
.asset-code{font-size:11px;color:var(--text-muted);font-family:monospace;}
.asset-right{text-align:right;flex-shrink:0;}
.asset-badges{display:flex;gap:6px;justify-content:flex-end;margin-bottom:4px;}
.badge{font-size:10px;font-weight:700;padding:3px 8px;border-radius:10px;letter-spacing:0.4px;}
.badge.payout{background:rgba(59,130,246,0.12);color:var(--blue);}
.badge.live{background:rgba(34,197,94,0.12);color:var(--green);}
.badge.open{background:rgba(34,197,94,0.10);color:var(--green);}
.badge.closed{background:rgba(239,68,68,0.10);color:var(--red);}
.badge.loading{background:rgba(251,191,36,0.12);color:#fbbf24;animation:pulse 1.2s infinite;}
.asset-sub{font-size:11px;color:var(--text-muted);}
.empty-state{text-align:center;padding:60px 24px;}
.empty-state h3{font-size:20px;margin-bottom:8px;}
.empty-state p{color:var(--text-dim);font-size:14px;max-width:460px;margin:0 auto;}
.footer{border-top:1px solid var(--border);background:var(--bg-nav);padding:16px 24px;margin-top:32px;}
.footer-inner{max-width:1200px;margin:0 auto;display:flex;
              justify-content:space-between;font-size:12px;color:var(--text-muted);flex-wrap:wrap;gap:8px;}
@media(max-width:640px){
  .header{padding:12px 16px;flex-wrap:wrap;gap:8px;}
  .logo h1{font-size:16px;}.logo p{font-size:11px;}
  .main{padding:16px;}
  .assets-grid{grid-template-columns:1fr;}
  .stats-grid{grid-template-columns:repeat(2,1fr);}
  .asset-card{padding:12px;}
}
</style>
</head>
<body>
<div class="header">
  <div class="logo">
    <div class="logo-icon">Q</div>
    <div><h1>QXChart MT4 Pro</h1><p id="subtitle">Live Quotex Asset List</p></div>
  </div>
  <div class="status-badge">
    <span class="status-dot offline" id="statusDot"></span>
    <span class="status-text" id="statusText">Connecting...</span>
  </div>
</div>
<div class="main">
  <div class="stats-grid">
    <div class="stat-card"><div class="label">Total Assets</div><div class="value blue" id="statAssets">0</div></div>
    <div class="stat-card"><div class="label">Open Now</div><div class="value green" id="statOpen">0</div></div>
    <div class="stat-card"><div class="label">With Live Data</div><div class="value" id="statLive">0</div></div>
    <div class="stat-card"><div class="label">Total Pushes</div><div class="value" id="statPushes">0</div></div>
  </div>
  <div class="search-box">
    <svg fill="none" viewBox="0 0 24 24" stroke="currentColor"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M21 21l-6-6m2-5a7 7 0 11-14 0 7 7 0 0114 0z"/></svg>
    <input type="text" id="searchInput" placeholder="Search assets... (e.g. USD, EUR, BDT, XAU)">
  </div>
  <div class="list-meta" id="listMeta">Loading asset list from broker...</div>
  <div class="assets-grid" id="assetsGrid"></div>
  <div class="empty-state" id="emptyState" style="display:none;">
    <h3 id="emptyTitle">Waiting for the asset list...</h3>
    <p id="emptyMsg">The instruments list is fetched from the broker right after login. If the bot just started, this page will fill automatically.</p>
  </div>
</div>
<div class="footer">
  <div class="footer-inner">
    <span>QXChart MT4 Pro - Live Dashboard &copy; 2026</span>
    <span>Click any asset to load its candles (same engine as the default asset)</span>
  </div>
</div>
<script>
const FLAGS={USD:"\u{1F1FA}\u{1F1F8}",EUR:"\u{1F1EA}\u{1F1FA}",GBP:"\u{1F1EC}\u{1F1E7}",JPY:"\u{1F1EF}\u{1F1F5}",AUD:"\u{1F1E6}\u{1F1FA}",NZD:"\u{1F1F3}\u{1F1FF}",CAD:"\u{1F1E8}\u{1F1E6}",CHF:"\u{1F1E8}\u{1F1ED}",BDT:"\u{1F1E7}\u{1F1E9}",ARS:"\u{1F1E6}\u{1F1F7}",INR:"\u{1F1EE}\u{1F1F3}",MXN:"\u{1F1F2}\u{1F1FD}",PHP:"\u{1F1F5}\u{1F1ED}",PKR:"\u{1F1F5}\u{1F1F0}",NGN:"\u{1F1F3}\u{1F1EC}",COP:"\u{1F1E8}\u{1F1F4}",IDR:"\u{1F1EE}\u{1F1E9}",EGP:"\u{1F1EA}\u{1F1EC}",DZD:"\u{1F1E9}\u{1F1FF}",BRL:"\u{1F1E7}\u{1F1F7}",ZAR:"\u{1F1FF}\u{1F1E6}",XAU:"\u{1F947}",XAG:"\u{1F948}",BTC:"\u{20BF}",ETH:"\u{26D3}"};
function getFlag(pair){const base=pair.replace(/-OTCq?$/,"").replace(/[-_].*$/,"");const codes=Object.keys(FLAGS).sort((a,b)=>b.length-a.length);let rem=base,f=[];for(const c of codes){if(rem.startsWith(c)){f.push(FLAGS[c]);rem=rem.slice(c.length);}}return f.join("")||"\u{1F4B1}";}
function esc(s){return String(s).replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;").replace(/"/g,"&quot;");}
function timeSince(ts){if(!ts)return"Never";const d=Math.floor((Date.now()-ts)/1000);if(d<3)return"Just now";if(d<60)return d+"s ago";if(d<3600)return Math.floor(d/60)+"m ago";return Math.floor(d/3600)+"h ago";}
let ASSETS=[],OD={},META={};

function badgeFor(a){
  const od=OD[a.asset];
  if(od&&(od.status==="queued"||od.status==="loading")) return '<span class="badge loading">'+(od.status==="loading"?"LOADING":"QUEUED")+'</span>';
  if(a.live) return '<span class="badge live">LIVE</span>';
  if(a.open) return '<span class="badge open">OPEN</span>';
  return '<span class="badge closed">CLOSED</span>';
}
function cardHTML(a){
  const payout=(a.payout!==null&&a.payout!==undefined&&!isNaN(Number(a.payout)))?("+"+a.payout+"%"):"--";
  const sub=a.live?(a.candleCount+" candles \u2022 "+timeSince(a.lastUpdate)):(a.open?"Click to load candles":"Market closed");
  return '<a class="asset-card'+(a.live?" live":"")+(a.open?"":" closed")+'" href="/pairs='+encodeURIComponent(a.pair)+'?asset='+encodeURIComponent(a.asset)+'">'
    +'<div class="asset-left"><span class="asset-flag">'+getFlag(a.pair)+'</span>'
    +'<div><div class="asset-name">'+esc(a.name||a.asset)+'</div>'
    +'<div class="asset-code">'+esc(a.asset)+'</div></div></div>'
    +'<div class="asset-right"><div class="asset-badges"><span class="badge payout">'+payout+'</span>'+badgeFor(a)+'</div>'
    +'<div class="asset-sub">'+sub+'</div></div></a>';
}
function renderAssets(){
  const search=document.getElementById("searchInput").value.toLowerCase().trim();
  const grid=document.getElementById("assetsGrid");
  const empty=document.getElementById("emptyState");
  document.getElementById("listMeta").textContent=
    "Showing "+ASSETS.length+" assets \u2022 frame "+(META.periodSeconds||60)+"s \u2022 "
    +"target "+(META.candleTarget||700)+" candles per asset \u2022 sorted: open first, highest payout";
  if(!ASSETS.length){
    grid.innerHTML="";
    empty.style.display="block";
    return;
  }
  empty.style.display="none";
  const filtered=ASSETS.filter(a=>(a.name+" "+a.asset).toLowerCase().includes(search));
  if(!filtered.length){
    grid.innerHTML='<div style="text-align:center;padding:40px;color:var(--text-dim);grid-column:1/-1;">No assets matching "'+esc(search)+'"</div>';
    return;
  }
  filtered.sort((x,y)=>{
    const ox=x.open?1:0,oy=y.open?1:0;
    if(ox!==oy)return oy-ox;
    return (Number(y.payout)||0)-(Number(x.payout)||0);
  });
  grid.innerHTML=filtered.map(cardHTML).join("");
}
async function loadStats(){
  try{
    const r=await fetch("/api/pairs",{cache:"no-store"});
    const d=await r.json();
    if(d.status==="OK"){
      const stats=d.stats||{};
      const isLive=stats.isLive;
      document.getElementById("statPushes").textContent=(stats.totalPushes||0).toLocaleString();
      document.getElementById("statLive").textContent=(d.pair_count||0);
      document.getElementById("statusDot").className="status-dot "+(isLive?"live":"offline");
      document.getElementById("statusText").textContent=isLive?"LIVE":"Waiting for data...";
    }
  }catch(e){}
}
async function loadAssets(){
  try{
    const r=await fetch("/api/assets",{cache:"no-store"});
    const d=await r.json();
    if(d.status==="OK"&&d.assets){
      ASSETS=d.assets;OD=d.onDemand||{};META=d;
      document.getElementById("statAssets").textContent=d.total;
      document.getElementById("statOpen").textContent=d.openCount;
      document.getElementById("subtitle").textContent=
        "Live Quotex Asset List \u2022 "+d.total+" instruments \u2022 "+d.openCount+" open";
      renderAssets();
    }else{
      document.getElementById("listMeta").textContent="Waiting for the broker asset list (instruments) after login...";
      document.getElementById("emptyState").style.display="block";
    }
  }catch(e){console.error(e);}
}
loadStats();loadAssets();
/* v3.0.73: the two original intervals were removed — the guarded pair below
   is the one that keeps running (and sleeps while the tab is hidden); having
   both pairs meant double polling */
/* v3.0.72 — dashboard hardening: fault dedup + the pollers sleep while hidden */
(function () {
  var seen = {};
  window.addEventListener("error", function (ev) {
    var m = String((ev && (ev.message || (ev.target && ev.target.src))) || "?");
    if (seen[m]) return;
    seen[m] = 1;
    try { console.warn("[HomeGuard] recovered:", m); } catch (e) {}
  });
  var _stats = setInterval(loadStats, 3000);
  var _assets = setInterval(loadAssets, 5000);
  function setPaused(p) {
    try {
      if (p) { clearInterval(_stats); clearInterval(_assets); }
      else { _stats = setInterval(loadStats, 3000); _assets = setInterval(loadAssets, 5000); }
    } catch (e) {}
  }
  document.addEventListener("visibilitychange", function () { setPaused(!!document.hidden); });
  if (document.hidden) setPaused(true);
})();

document.getElementById("searchInput").addEventListener("input",renderAssets);
</script>
</body>
</html>"""

_WEB_CHART_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1.0,maximum-scale=5.0,user-scalable=yes,viewport-fit=cover">
<meta name="theme-color" content="#0a0e17">
<title>PAIR_DISPLAY - Live Chart | QXChart MT4</title>
<!-- ===== BADI-CHARTS-V2 v2.38.2 WEBGL EDITION (single-file canvas chart) ===== -->
<script src="https://cdn.jsdelivr.net/gh/salahbadi19/BADI-CHARTS-V2@v2.38.2/chart-webgl.js"></script>
<style>
CSS_HERE
html,body{height:100%;width:100%;overflow:hidden;}
body{height:100vh;display:flex;flex-direction:column;overflow:hidden;}
.nav{display:flex;align-items:center;gap:10px;padding:10px 16px;
     background:var(--bg-nav);border-bottom:1px solid var(--border);flex-shrink:0;}
.nav-back{color:var(--text-dim);display:flex;text-decoration:none;}
.nav-back:hover{color:#fff;}
.nav-sep{width:1px;height:16px;background:var(--border);}
.nav-brand{font-size:13px;color:var(--text-dim);}
.nav-engine{font-size:11px;color:var(--text-muted);border:1px solid var(--border);
            border-radius:10px;padding:2px 8px;margin-left:auto;}
.chart-header{display:flex;align-items:center;padding:12px 16px;
              background:var(--bg-nav);border-bottom:1px solid var(--border);
              flex-shrink:0;flex-wrap:wrap;gap:8px 16px;}
.chart-header-left{display:flex;align-items:baseline;gap:12px;flex-wrap:wrap;flex:1;}
.pair-title{font-size:18px;font-weight:700;white-space:nowrap;}
.current-price{font-size:24px;font-weight:700;font-family:'SF Mono','Fira Code',monospace;white-space:nowrap;transition:color 300ms ease;}
.price-change{font-size:13px;font-weight:600;font-family:monospace;white-space:nowrap;}
.price-change.up{color:var(--green);}
.price-change.down{color:var(--red);}
.tf-bar{display:flex;align-items:center;gap:6px;margin-left:auto;}
.tf-btn{background:transparent;color:var(--text-dim);border:1px solid var(--border);
        border-radius:8px;padding:5px 10px;font-size:12px;font-weight:600;cursor:pointer;
        display:flex;align-items:center;gap:5px;transition:all 150ms ease;font-family:inherit;}
.tf-btn:hover{color:#fff;border-color:var(--blue);}
.tf-btn.active{color:#fff;background:var(--blue);border-color:var(--blue);}
.tf-dot{width:6px;height:6px;border-radius:50%;background:var(--text-muted);display:inline-block;}
.tf-dot.ready{background:var(--green);}
.tf-dot.loading{background:#f59e0b;animation:pulseDot 1s infinite;}
.tf-dot.error-dot{background:var(--red);}
@keyframes pulseDot{50%{opacity:0.35;}}
/* v12.1: days dialog + disabled state */
.tf-btn.disabled{opacity:0.45;cursor:default;}
.tf-btn.disabled:hover{color:var(--text-dim);border-color:var(--border);}
.modal-back{position:absolute;inset:0;display:none;align-items:center;justify-content:center;
            background:rgba(5,8,15,0.78);z-index:40;}
.modal-box{background:#111827;border:1px solid var(--border);border-radius:14px;
           padding:20px 22px;width:min(340px,88vw);box-shadow:0 12px 40px rgba(0,0,0,0.55);}
.modal-title{font-size:16px;font-weight:700;color:#e5e7eb;margin-bottom:6px;}
.modal-sub{font-size:12px;color:var(--text-dim);margin-bottom:12px;line-height:1.7;}
.days-chips{display:flex;gap:6px;flex-wrap:wrap;margin-bottom:12px;}
.chip{background:transparent;color:var(--text-dim);border:1px solid var(--border);
      border-radius:8px;padding:5px 12px;font-size:12px;font-weight:600;cursor:pointer;
      font-family:inherit;transition:all 150ms ease;}
.chip:hover{color:#fff;border-color:var(--blue);}
.chip.sel{color:#fff;background:var(--blue);border-color:var(--blue);}
.days-input{width:100%;box-sizing:border-box;background:#0a0e17;color:#e5e7eb;
            border:1px solid var(--border);border-radius:8px;padding:9px 12px;
            font-size:15px;font-family:inherit;margin-bottom:14px;outline:none;}
.days-input:focus{border-color:var(--blue);}
.modal-btns{display:flex;gap:8px;justify-content:flex-end;}
.m-btn{border-radius:8px;padding:8px 16px;font-size:13px;font-weight:600;cursor:pointer;
       font-family:inherit;border:1px solid var(--border);background:transparent;color:var(--text-dim);}
.m-btn:hover{color:#fff;}
.m-ok{background:var(--blue);border-color:var(--blue);color:#fff;}
.m-ok:hover{background:#2563eb;}
.chart-wrap{flex:1;position:relative;background:var(--bg-primary);min-height:0;width:100%;overflow:hidden;}
#chartContainer{position:absolute;inset:0;width:100%;height:100%;}
#chart{position:absolute;inset:0;width:100%;height:100%;display:block;touch-action:none;}
.overlay{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;
         background:rgba(10,14,23,0.92);z-index:10;}
.overlay-box{text-align:center;padding:24px;max-width:400px;}
/* the app icon (three candles from the logo) instead of the loading circle —
   owner request v3.0.51: the EXACT logo animation, every movement as it is
   (strokes drawn one by one, the body pop, then the single whole-icon pulse),
   replayed in an endless loop while loading — no new movement was added */
.spinner{margin:0 auto 16px;color:#3b82f6;}
.spinner svg{display:block;overflow:visible;}
.spinner .dr{stroke-dasharray:1;stroke-dashoffset:1;opacity:0;}
.spinner .body{opacity:0;transform-box:fill-box;transform-origin:center;}
.spinner .pulse{transform-box:fill-box;transform-origin:center;}
.spinner.play .dr{animation:cndDraw var(--t) cubic-bezier(.65,0,.35,1) var(--d) both;}
.spinner.play .body{animation:cndBody .7s cubic-bezier(.34,1.56,.64,1) .40s both;}
.spinner.play .pulse{animation:cndPulse .6s ease-in-out 1.30s both;}
@keyframes cndDraw{0%{opacity:0;stroke-dashoffset:1}1%{opacity:1}100%{opacity:1;stroke-dashoffset:0}}
@keyframes cndBody{0%{opacity:0;transform:scaleY(0)}25%{opacity:1}100%{opacity:1;transform:scaleY(1)}}
@keyframes cndPulse{0%,100%{transform:scale(1)}50%{transform:scale(1.07)}}
@media (prefers-reduced-motion:reduce){
  .spinner .dr{opacity:1!important;animation:none!important;stroke-dashoffset:0!important}
  .spinner .body{opacity:1!important;animation:none!important;transform:none!important}
  .spinner .pulse{animation:none!important;transform:none!important}
}
.overlay p{font-size:14px;color:var(--text-dim);}
.overlay .err-title{font-size:16px;font-weight:700;color:var(--red);margin-bottom:8px;}
@media(max-width:380px){.nav{padding:6px 10px;}.chart-header{padding:8px 10px;}.pair-title{font-size:14px;}.current-price{font-size:18px;}}
@media(max-width:600px){.pair-title{font-size:16px;}.current-price{font-size:20px;}}
</style>
</head>
<body>
<div class="nav">
  <a href="/" class="nav-back"><svg width="20" height="20" fill="none" viewBox="0 0 24 24" stroke="currentColor"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M15 19l-7-7 7-7"/></svg></a>
  <div class="nav-sep"></div>
  <span class="nav-brand">QXChart MT4 Pro</span>
  <span class="nav-engine" id="engineBadge">BADI WebGL</span>
</div>
<div class="chart-header">
  <div class="chart-header-left">
    <span class="pair-title" id="pairTitle">PAIR_DISPLAY</span>
    <span class="current-price" id="currentPrice">---</span>
    <span class="price-change" id="priceChange"></span>
  </div>
  <!-- v12.0: timeframe switcher (5S / 1M / 5M) + v12.1 days dialog + JSON export -->
  <div class="tf-bar" id="tfBar">
    <button class="tf-btn" data-sec="5">5S<span class="tf-dot" id="tfDot5" title="5S"></span></button>
    <button class="tf-btn active" data-sec="60">1M<span class="tf-dot" id="tfDot60" title="1M"></span></button>
    <button class="tf-btn" data-sec="300">5M<span class="tf-dot" id="tfDot300" title="5M"></span></button>
    <div class="nav-sep"></div>
    <button class="tf-btn disabled" id="btnDays" title="عدد أيام الشموع / candle days">DAYS</button>
    <button class="tf-btn" id="btnJson" title="Download candles as JSON">JSON</button>
  </div>
</div>
<div class="chart-wrap">
  <div id="chartContainer">
    <canvas id="chart"></canvas>
  </div>
  <div class="overlay" id="loadingOverlay">
    <div class="overlay-box" id="overlayBox">
      <div class="spinner play"><svg viewBox="-2 -4 68 64" width="66" height="62" aria-hidden="true"><g class="pulse" fill="none" stroke="currentColor" stroke-width="5" stroke-linecap="round"><path class="dr" style="--t:.45s;--d:.15s" pathLength="1" d="M10 14V46"/><path class="dr" style="--t:.25s;--d:.5s" pathLength="1" d="M10 21H2"/><path class="dr" style="--t:.25s;--d:.6s" pathLength="1" d="M10 39H18"/><rect class="body" x="24" y="12" width="16" height="32" rx="3" fill="currentColor" stroke="none"/><path class="dr" style="--t:.3s;--d:.8s" pathLength="1" d="M32 12V0"/><path class="dr" style="--t:.3s;--d:.8s" pathLength="1" d="M32 44V54"/><path class="dr" style="--t:.45s;--d:.55s" pathLength="1" d="M54 22V54"/><path class="dr" style="--t:.25s;--d:.9s" pathLength="1" d="M54 29H46"/><path class="dr" style="--t:.25s;--d:1s" pathLength="1" d="M54 47H62"/></g></svg></div>
      <p>Loading chart data...</p>
      <p id="odStatusLine" style="display:none;font-size:12px;color:#3b82f6;margin-top:6px;"></p>
    </div>
  </div>
  <!-- v12.1: days dialog -- asks how many DAYS of candles to load on tf switch -->
  <div class="modal-back" id="daysModal">
    <div class="modal-box">
      <div class="modal-title" id="daysTitle">5M</div>
      <div class="modal-sub">كم يوم من الشموع تريد تحميله؟<br>How many days of candles to load?</div>
      <div class="days-chips" id="daysChips"></div>
      <input type="number" id="daysInput" class="days-input" min="1" step="1" value="3">
      <div class="modal-btns">
        <button class="m-btn" id="daysCancel">إلغاء</button>
        <button class="m-btn m-ok" id="daysOk">تحميل</button>
      </div>
    </div>
  </div>
</div>
<script>
// ===== BADI-CHARTS-V2 (WebGL edition) — same dark theme as the rest of the app =====
/* v3.0.72 — page shield: fault dedup, GL context-loss recovery, stuck-overlay card */
(function () {
  var seen = {};
  function once(msg) {
    if (seen[msg]) return false;
    seen[msg] = 1;
    try { console.warn("[WebGuard] recovered:", msg); } catch (e) {}
    return true;
  }
  window.onerror = function (msg) { once(String(msg)); return true; };
  window.addEventListener("unhandledrejection", function (ev) {
    once("promise: " + String((ev.reason && ev.reason.message) || ev.reason || "?"));
  });
  /* the spinner overlay never spins forever */
  setInterval(function () {
    try {
      var ol = document.getElementById("loadingOverlay");
      if (!ol || ol.style.display === "none") return;
      var t = ol.getAttribute("data-t0");
      if (!t) { ol.setAttribute("data-t0", String(Date.now())); return; }
      if (Date.now() - Number(t) > 45000 && !ol.getAttribute("data-err")) {
        ol.setAttribute("data-err", "1");
        if (typeof showOverlayError === "function") {
          showOverlayError("Still loading",
            "The candles are taking unusually long -- the page keeps trying; reload if this persists.");
        }
      }
    } catch (e) {}
  }, 5000);
  /* GL context-loss guard on every canvas inside #chartContainer (a watcher) */
  function guard(c) {
    if (!c || c.__wg) return;
    c.__wg = 1;
    c.addEventListener("webglcontextlost", function (e) {
      try { e.preventDefault(); } catch (_) {}
      once("webgl-context-lost");
    }, false);
    c.addEventListener("webglcontextrestored", function () {
      once("webgl-context-restored");
      try {
        if (window.chart) {
          if (window.chart.updateLayout) window.chart.updateLayout();
          if (window.chart.autoScale) window.chart.autoScale();
          if (window.chart.invalidate) window.chart.invalidate();
        }
      } catch (_) {}
    }, false);
  }
  try {
    var host = document.getElementById("chartContainer");
    if (host && window.MutationObserver) {
      var mo = new MutationObserver(function (rs) {
        for (var i = 0; i < rs.length; i++) {
          var add = rs[i].addedNodes || [];
          for (var j = 0; j < add.length; j++) {
            if (add[j] && add[j].tagName === "CANVAS") guard(add[j]);
            if (add[j] && add[j].querySelectorAll) {
              var cs = add[j].querySelectorAll("canvas");
              for (var k = 0; k < cs.length; k++) guard(cs[k]);
            }
          }
        }
      });
      mo.observe(host, { childList: true, subtree: true });
    }
  } catch (e) {}
})();

// Library API used here (chart-webgl.js):
//   new BadiCharts(canvas, {symbol, timeframe, theme, countdown, timezone})
//   chart.setData(candles, {keepView:true})   candles: {time(sec), open, high, low, close}
//   chart.update(candle)                      real-time tick (in-place or append)
//   chart.setTimeframe({label, ms})           switch candle width
//   chart.start()                             rAF render loop
// ===== the app icon (the three candles from the logo) — replaces the old
// loading circle (owner request v3.0.51): the EXACT logo animation with nothing
// added — the strokes draw one by one, the body pops in, then the single
// whole-icon pulse; cndSpinReplay() re-runs that same reveal in a loop =====
const CND_ICON = '<svg viewBox="-2 -4 68 64" width="66" height="62" aria-hidden="true"><g class="pulse" fill="none" stroke="currentColor" stroke-width="5" stroke-linecap="round"><path class="dr" style="--t:.45s;--d:.15s" pathLength="1" d="M10 14V46"/><path class="dr" style="--t:.25s;--d:.5s" pathLength="1" d="M10 21H2"/><path class="dr" style="--t:.25s;--d:.6s" pathLength="1" d="M10 39H18"/><rect class="body" x="24" y="12" width="16" height="32" rx="3" fill="currentColor" stroke="none"/><path class="dr" style="--t:.3s;--d:.8s" pathLength="1" d="M32 12V0"/><path class="dr" style="--t:.3s;--d:.8s" pathLength="1" d="M32 44V54"/><path class="dr" style="--t:.45s;--d:.55s" pathLength="1" d="M54 22V54"/><path class="dr" style="--t:.25s;--d:.9s" pathLength="1" d="M54 29H46"/><path class="dr" style="--t:.25s;--d:1s" pathLength="1" d="M54 47H62"/></g></svg>';
/* v3.0.51 (owner request): the icon keeps running its ORIGINAL logo animation
   while loading — the same replay the splash screen uses (drop .play, force a
   reflow, add it back), so the reveal loops with no new movement added. The
   loop skips itself whenever the overlay is hidden or holds an error. */
function cndSpinReplay(){
  const ol = document.getElementById("loadingOverlay");
  if(!ol || ol.style.display === "none") return;
  const sp = ol.querySelector(".spinner");
  if(!sp) return;
  sp.classList.remove("play");
  void sp.getBoundingClientRect();
  sp.classList.add("play");
}
cndSpinReplay();
setInterval(cndSpinReplay, 2200);
const PAIR_NAME = "PAIR_NAME_RAW";
const ASSET_CODE = "ASSET_CODE_RAW";   // real api code, e.g. USDDZD_otc
let odRequested = false;               // /api/request-asset sent?
let odMode = false;                    // waiting for the on-demand fetch
let odDeadline = 0;                    // give up after 150s
let candles = [];       // local mirror: [{t, open, high, low, close}] (header calc)
let digits = 5;
let initialized = false;
let chart = null;       // BadiCharts instance
let curDigits = -1;     // last decimals pushed into the chart

// Colors (match the existing palette)
const C = {
  bg:"#0a0e17", grid:"#1a2235", up:"#22c55e", down:"#ef4444",
  text:"#9ca3af", textBright:"#e5e7eb", crosshair:"rgba(255,255,255,0.3)",
  border:"#1f2937", accent:"#3b82f6"
};

// ===== helpers =====
function fmtPrice(p){ return Number(p).toFixed(digits); }
function fmtTfLabel(sec){
  if(sec < 60) return sec + "S";
  if(sec % 3600 === 0) return (sec / 3600) + "H";
  return (sec / 60) + "M";
}
// Infer the candle width (in seconds) from the most common time delta,
// so the BadiCharts timeframe snapping + countdown match the real feed.
function computeTimeframe(cs){
  if(!cs || cs.length < 3) return {label:"1M", ms:60000};
  const counts = {};
  let best = 60, bestN = 0;
  for(let i = 1; i < cs.length; i++){
    const d = cs[i].t - cs[i-1].t;
    if(d <= 0 || d > 86400) continue;
    counts[d] = (counts[d] || 0) + 1;
    if(counts[d] > bestN){ bestN = counts[d]; best = d; }
  }
  return {label: fmtTfLabel(best), ms: best * 1000};
}

// ===== v11.0 client-side verification (لا ترسم الشموع قبل التأكد من سلامتها) =====
// The server already gates /api/candles behind validation. This is the second
// belt: even if a broken batch slips through, it is NOT drawn on the chart --
// the loading overlay stays and polling continues.
function candlesLookSane(cs){
  if(!cs || cs.length < 30) return false;               // partial dataset
  let bad = 0;
  for(let i = 0; i < cs.length; i++){
    const c = cs[i];
    if(!(c.t > 0 && c.open > 0 && c.high > 0 && c.low > 0 && c.close > 0)){ bad++; continue; }
    if(c.high < c.low ||
       c.high < Math.max(c.open, c.close) - 1e-9 ||
       c.low  > Math.min(c.open, c.close) + 1e-9) bad++;  // broken OHLC envelope
  }
  if(bad / cs.length > 0.02) return false;               // >2% malformed candles
  for(let i = 1; i < cs.length; i++){                    // strictly increasing time
    if(!(cs[i].t > cs[i-1].t)) return false;
  }
  return true;
}

function showVerifying(n){
  const line = document.getElementById("odStatusLine");
  if(line){
    line.style.display = "block";
    line.textContent = n > 0
      ? "Verifying " + n + " candles before drawing..."
      : "Waiting for complete candle data...";
  }
}

function showOverlayError(title, msg){
  const box = document.getElementById("overlayBox");
  const ol = document.getElementById("loadingOverlay");
  if(!box || !ol) return;
  ol.style.display = "flex";
  box.innerHTML = '<div class="err-title">' + title + '</div>'
                + '<p>' + msg + '</p>'
                + '<p style="margin-top:8px;">URL: /pairs=' + encodeURIComponent(PAIR_NAME) + '</p>';
  const sp = box.querySelector(".spinner"); if(sp) sp.style.display = "none";
}

// ===== chart creation =====
function createChart(tf){
  const ChartCls = window.BadiCharts || window.BadiChartsWebGL;
  if(typeof ChartCls !== "function"){
    showOverlayError("Chart library failed to load",
      "BADI-CHARTS-V2 (chart-webgl.js) could not be fetched from the CDN. Check the internet connection and reload.");
    return false;
  }
  const canvas = document.getElementById("chart");
  let tz = null;
  try{ tz = Intl.DateTimeFormat().resolvedOptions().timeZone || null; }catch(e){}
  chart = new ChartCls(canvas, {
    symbol: {
      label: PAIR_NAME,
      priceScale: Math.pow(10, digits),
      decimals: digits
    },
    timeframe: {label: tf.label, ms: tf.ms},
    theme: {
      bg: C.bg, grid: C.grid, gridStrong: "#243044",
      axisBg: "#0d1117", axisBorder: C.border, axisText: C.text,
      text: C.text, textDim: C.text, textBright: C.textBright, textFade: "#6b7280",
      bull: C.up, bear: C.down,
      bullVol: "rgba(34,197,94,0.45)", bearVol: "rgba(239,68,68,0.45)",
      accent: C.accent, crosshair: C.crosshair, crosshairLabel: "#1f2937",
      currentPriceBull: C.up, currentPriceBear: C.down
    },
    countdown: {enabled: true, color: C.textBright, fontSize: 11, offsetX: 8},
    timezone: tz,
    /* v3.0.36 (owner command): keep the 24-hour style for local-time labels —
       the browser page already displayed the user's timezone; hour12 was implicit. */
    hour12: false
  });
  chart.start();
  const badge = document.getElementById("engineBadge");
  if(badge){
    const webgl = chart._glBackend && chart._glBackend.ready === true;
    badge.textContent = webgl ? "BADI WebGL" : "BADI Canvas2D";
  }
  return true;
}

// ===== price header =====
function updatePriceHeader(){
  if(!candles || candles.length === 0) return;
  const last = candles[candles.length - 1];
  const first = candles[0];
  const priceEl = document.getElementById("currentPrice");
  const changeEl = document.getElementById("priceChange");
  const newP = Number(last.close).toFixed(digits);
  if(priceEl){
    if(priceEl.textContent !== newP && priceEl.textContent !== "---"){
      priceEl.style.color = last.close >= last.open ? "#22c55e" : "#ef4444";
      setTimeout(() => { priceEl.style.color = ""; }, 300);
    }
    priceEl.textContent = newP;
  }
  if(changeEl){
    const change = last.close - first.open;
    const pct = first.open > 0 ? (change / first.open * 100) : 0;
    const sign = change >= 0 ? "+" : "";
    changeEl.textContent = sign + change.toFixed(digits) + " (" + sign + pct.toFixed(2) + "%)";
    changeEl.className = "price-change " + (change >= 0 ? "up" : "down");
  }
}

// ===== v12.0 multi-timeframe switcher + v12.1 days dialog + JSON export =====
const TF_LIST = [{sec:5,label:"5S"},{sec:60,label:"1M"},{sec:300,label:"5M"}];
let curTFSec = 60, curTFLabel = "1M";
const tfDrawn = {};                                    // sec -> drawn once (keepView)
const TF_FULL_POLL_MS = {5: 2000, 60: 500, 300: 2000}; // full-resync rate per tf
let lastFullFetch = 0;
// ===== v12.1: days-of-candles dialog state =====
const TF_DAYS_DEFAULT = {5: 1, 300: 3};                // dialog default per tf
const TF_DAYS_MAX = {5: 30, 10: 30, 15: 30, 30: 30, 300: 180};  // v3.0.63: seconds frames take the unified 30-day cap (was 1 day)
const TF_DAYS_CHIPS = {5: [1], 300: [1,3,5,7,14,30,90]};
const TF_LIMIT_MAX = 250000;                           // matches TF_SERVE_HARD_MAX
const tfDays = {};          // sec -> last days the user requested
const tfStatusDays = {};    // sec -> depth reported by /api/tf-status
const tfStatusJob = {};     // sec -> background job status (queued/loading/ready/error)
const tfSeenDays = {};      // sec -> depth of the data currently on the chart
const tfFullFetched = {};   // sec -> one big &limit fetch done for this tf
const tfWantFull = {};      // sec -> keep big fetches until the requested depth lands
const lastSig = {};         // sec -> signature of the drawn series (skip redundant setData)
function tfQuery(){ return curTFSec === 60 ? "" : "&tf=" + curTFLabel; }
function fmtDaysLabel(d){
  if(d === undefined || d === null || isNaN(Number(d))) return "DAYS";
  const n = Number(d);
  return (n % 1 === 0 ? n : n.toFixed(1)) + "D";
}
function tfNeedsFetch(){
  const minMs = TF_FULL_POLL_MS[curTFSec] || 500;
  if(Date.now() - lastFullFetch < minMs - 40) return false;
  lastFullFetch = Date.now();
  return true;
}
async function pollTfStatus(){
  try{
    const r = await fetch("/api/tf-status?pair=" + encodeURIComponent(PAIR_NAME), {cache:"no-store"});
    if(!r.ok) return;
    const d = await r.json();
    (d.timeframes || []).forEach(tf => {
      const dot = document.getElementById("tfDot" + tf.seconds);
      if(dot){
        let cls = "tf-dot";
        if(tf.state === "ready") cls += " ready";
        else if(tf.state === "error") cls += " error-dot";
        else if(tf.state !== "none") cls += " loading";
        dot.className = cls;
        dot.title = tf.label + ": " + tf.state + (tf.candles ? " (" + tf.candles + " candles)" : "")
                  + (tf.days ? " — " + tf.days + " day(s)" : "");
      }
      if(typeof tf.days === "number" && tf.days !== null) tfStatusDays[tf.seconds] = tf.days;
      tfStatusJob[tf.seconds] = tf.job || "none";
    });
    updateDaysBtn();
  }catch(e){}
}
// ===== v12.1: days dialog =====
function markChips(){
  const v = parseFloat(document.getElementById("daysInput").value);
  document.querySelectorAll("#daysChips .chip").forEach(b =>
    b.classList.toggle("sel", parseFloat(b.textContent) === v));
}
function openDaysDialog(sec){
  if(sec === 60) return;              // 1M uses the standard engine
  sec = Number(sec);
  const max = TF_DAYS_MAX[sec] || 30;
  const chipsEl = document.getElementById("daysChips");
  chipsEl.innerHTML = "";
  (TF_DAYS_CHIPS[sec] || [1,3,7]).filter(x => x <= max).forEach(d => {
    const b = document.createElement("button");
    b.className = "chip"; b.textContent = d;
    b.addEventListener("click", () => {
      document.getElementById("daysInput").value = d; markChips();
    });
    chipsEl.appendChild(b);
  });
  const inp = document.getElementById("daysInput");
  inp.max = max; inp.min = 1;
  inp.value = tfDays[sec] || TF_DAYS_DEFAULT[sec] || 1;
  document.getElementById("daysTitle").textContent =
    "فريم " + fmtTfLabel(sec) + " — عدد الأيام";
  const modal = document.getElementById("daysModal");
  modal.dataset.sec = sec;
  modal.style.display = "flex";
  markChips();
}
function updateDaysBtn(){
  const btn = document.getElementById("btnDays");
  if(!btn) return;
  if(curTFSec === 60){
    btn.textContent = "DAYS";
    btn.classList.add("disabled");
    btn.title = "Days selector applies to 5S / 5M timeframes (1M uses the standard load)";
  } else {
    btn.classList.remove("disabled");
    btn.textContent = fmtDaysLabel(tfDays[curTFSec] !== undefined ? tfDays[curTFSec] : tfStatusDays[curTFSec]);
    btn.title = "عدد أيام الشموع المحمّلة لفريم " + curTFLabel + " — اضغط للتغيير / click to change";
  }
}
function requestTfLoad(sec, days){
  const label = fmtTfLabel(sec);
  tfDays[sec] = days;
  fetch("/api/tf-load?pair=" + encodeURIComponent(PAIR_NAME)
        + "&tf=" + label + "&days=" + days, {cache:"no-store"})
    .then(r => r.json()).catch(() => {});
  // force the next fetch to pull the FULL new dataset once the reload lands
  tfWantFull[sec] = true;
  tfFullFetched[sec] = false;
  tfDrawn[sec] = false;
  lastSig[sec] = null;
  lastFullFetch = 0;
  if(curTFSec === sec && !candles.length){
    showVerifying(0);
    const line = document.getElementById("odStatusLine");
    if(line) line.textContent = "Loading " + days + " day(s) of " + label + "...";
    const ol = document.getElementById("loadingOverlay");
    if(ol) ol.style.display = "flex";
  }
  updateDaysBtn();
}
function switchTF(sec){
  sec = Number(sec);
  if(!sec || sec === curTFSec) return;
  curTFSec = sec;
  curTFLabel = (TF_LIST.find(t => t.sec === sec) || {label: sec < 60 ? sec + "S" : (sec / 60) + "M"}).label;
  document.querySelectorAll("#tfBar .tf-btn[data-sec]").forEach(b =>
    b.classList.toggle("active", Number(b.dataset.sec) === sec));
  candles = [];                       // drop the other timeframe's mirror
  showVerifying(0);
  const line = document.getElementById("odStatusLine");
  if(line) line.textContent = "Loading " + curTFLabel + " timeframe...";
  const ol = document.getElementById("loadingOverlay");
  if(ol) ol.style.display = "flex";
  lastFullFetch = 0;
  fetchFullCandles();                 // immediate fetch for the new tf
  updateDaysBtn();
  if(sec !== 60) openDaysDialog(sec); // v12.1: ask how many days to load
}
document.querySelectorAll("#tfBar .tf-btn[data-sec]").forEach(b =>
  b.addEventListener("click", () => switchTF(b.dataset.sec)));
document.getElementById("btnDays").addEventListener("click", () => {
  if(curTFSec === 60) return;         // disabled for 1M (standard engine)
  openDaysDialog(curTFSec);
});
document.getElementById("daysCancel").addEventListener("click", () => {
  document.getElementById("daysModal").style.display = "none";
});
document.getElementById("daysOk").addEventListener("click", () => {
  const modal = document.getElementById("daysModal");
  const sec = Number(modal.dataset.sec);
  const max = TF_DAYS_MAX[sec] || 30;
  let d = parseFloat(document.getElementById("daysInput").value);
  if(!(d > 0)) d = TF_DAYS_DEFAULT[sec] || 1;
  d = Math.max(1, Math.min(d, max));
  modal.style.display = "none";
  requestTfLoad(sec, d);
});
document.getElementById("daysInput").addEventListener("input", markChips);
document.getElementById("btnJson").addEventListener("click", () => {
  window.location.href = "/api/export?pair=" + encodeURIComponent(PAIR_NAME) + "&tf=" + curTFLabel;
});

// ===== data fetching =====
// v12.1: merge a newer poll window into the locally kept FULL dataset, so a
// deep 5S/5M chart stays intact while polls only carry the newest candles.
function mergeCandles(base, fresh){
  if(!base.length) return fresh;
  if(!fresh.length) return base;
  if(fresh[0].t < base[0].t) return fresh;      // server sent an older start (deeper reload)
  const map = new Map();
  for(const c of base) map.set(c.t, c);
  for(const c of fresh) map.set(c.t, c);        // fresh wins on overlap
  const out = Array.from(map.values());
  out.sort((a,b) => a.t - b.t);
  return out;
}
async function fetchFullCandles(){
  try{
    if(!tfNeedsFetch()) return;       // per-timeframe full-resync rate
    // v12.1: the FIRST draw of a timeframe pulls the FULL dataset; a pending
    // days-reload goes big ONLY once its background job finished (job=ready)
    // -- during the load the old validated entry keeps being served light.
    const pendingReload = tfWantFull[curTFSec] === true
        && tfStatusJob[curTFSec] === "ready"
        && tfStatusDays[curTFSec] !== undefined
        && Number(tfStatusDays[curTFSec]) === Number(tfDays[curTFSec]);
    const big = curTFSec !== 60 && (!tfFullFetched[curTFSec] || pendingReload);
    const limQ = big ? "&limit=" + TF_LIMIT_MAX : "";
    const r = await fetch("/api/candles?pair=" + encodeURIComponent(PAIR_NAME) + tfQuery() + limQ, {cache:"no-store"});
    if(!r.ok){
      // HTTP 404 = this asset has no candles in the bot yet. Trigger the
      // on-demand load (same engine as the default asset) and keep polling.
      // (Only the 1M flow uses the on-demand engine.)
      if(!initialized && curTFSec === 60){
        if(!odRequested) ensureAssetData();
        else if(Date.now() > odDeadline){
          odMode = false;
          showOverlayError("No candle data",
            "The on-demand fetch timed out for " + ASSET_CODE + ". Reload the page to retry.");
        }
      }
      return;
    }
    const data = await r.json();
    // ===== v11.0 validation gate (client side) =====
    // Server says the candles are not verified yet (history still loading or
    // verification failed) -- do NOT draw them, keep the loading overlay.
    if(data.status === "LOADING" || data.validated === false){
      if(!tfDrawn[curTFSec]) showVerifying(data.candle_count || 0);
      return;
    }
    if(data.status === "OK" && data.candles && data.candles.length > 0){
      digits = data.digits || 5;
      // Normalize: API sends {t, open, high, low, close} (unix seconds)
      let raw = data.candles.map(c => ({
        t: Number(c.t || c.time || 0),
        open: Number(c.open), high: Number(c.high),
        low: Number(c.low), close: Number(c.close)
      })).filter(c => c.t > 0 && c.open > 0);
      raw.sort((a,b) => a.t - b.t);
      // Deduplicate by time (last wins)
      const seen = new Set();
      raw = raw.filter(c => { if(seen.has(c.t)) return false; seen.add(c.t); return true; });

      candles = raw;
      // v12.1: depth-aware data intake
      // - 1M keeps v9.0 replace semantics (server sends the full window)
      // - `days` changed on the server (days dialog reload) -> replace
      // - poll window inside the kept full dataset -> merge, keep the depth
      const srvDays = (typeof data.days === "number") ? data.days : null;
      let replaced = false;
      if(curTFSec === 60){
        candles = raw; replaced = true;               // full window every poll
      } else if(srvDays !== null && tfSeenDays[curTFSec] !== srvDays){
        tfSeenDays[curTFSec] = srvDays;
        candles = raw; replaced = true;               // depth changed
        if(tfWantFull[curTFSec] === true && srvDays === tfDays[curTFSec]){
          // requested depth is now validated but arrived in the small window
          // -> pull the full dataset on the next poll
          tfFullFetched[curTFSec] = false;
        }
      } else {
        candles = mergeCandles(candles, raw);
      }
      if(candles.length > TF_LIMIT_MAX) candles = candles.slice(-TF_LIMIT_MAX);
      if(big){
        tfFullFetched[curTFSec] = true;
        if(srvDays !== null && tfDays[curTFSec] !== undefined && srvDays === tfDays[curTFSec]){
          tfWantFull[curTFSec] = false;               // requested depth has landed
        }
      }
      if(candles.length === 0) return;
      // Second client-side check: never hand strange/partial data to the chart.
      if(!candlesLookSane(candles)){
        if(!tfDrawn[curTFSec]) showVerifying(candles.length);
        return;
      }

      // Build the chart on the first successful fetch (digits are known now).
      const tf = computeTimeframe(candles);
      if(!chart){
        if(!createChart(tf)) return;   // library missing -> error overlay shown
      } else if(tf.ms !== chart.timeframe.ms){
        chart.setTimeframe(tf);        // candle width changed (5S / 1M / 5M switch)
      }
      // Keep the price-axis precision in sync with the feed.
      if(curDigits !== digits && typeof chart.setSymbol === "function"){
        try{
          chart.setSymbol({label: PAIR_NAME, priceScale: Math.pow(10, digits), decimals: digits});
          curDigits = digits;
        }catch(e){}
      }

      // BadiCharts format: {time(sec), open, high, low, close}
      const series = candles.map(c => ({
        time: c.t, open: c.open, high: c.high, low: c.low, close: c.close
      }));
      // v12.1: skip the full setData when the SERIES did not change (a 10-day
      // 5S series is big; re-uploading identical data every poll would
      // stutter). The forming candle's OHLC is excluded on purpose -- those
      // updates arrive through chart.update() on the 50ms tick path.
      const lc = candles[candles.length - 1];
      const sig = candles.length + "|" + candles[0].t + "|" + lc.t;
      // keepView: the FIRST draw of each timeframe resets the viewport; later
      // resyncs must not fight the user's zoom/pan position.
      let drawnNow = false;
      if(replaced || sig !== lastSig[curTFSec]){
        chart.setData(series, {keepView: !!tfDrawn[curTFSec]});
        lastSig[curTFSec] = sig;
        drawnNow = true;
      }
      tfDrawn[curTFSec] = true;

      /* v3.0.53 (أمر المالك: «خليها تبقا ضاهرة حتا يتم ارسال الشموع الى الشارت»):
         أيقونة الشعار تبقى ظاهرة حتى تُرسَل الشموع فعليًا إلى الشارت — الإخفاء
         لا يعمل إلا إذا مرّ هذا الرد فعلاً عبر chart.setData()، وبعد إطار رسم
         كامل حتى تكون الشموع مرسومة على الشاشة قبل رحيل الأيقونة. */
      const ol = document.getElementById("loadingOverlay");
      if(ol && candles.length > 0 && drawnNow){
        requestAnimationFrame(function(){
          requestAnimationFrame(function(){ ol.style.display = "none"; });
        });
      }

      if(!initialized) initialized = true;
      updatePriceHeader();
    } else if(!initialized && curTFSec === 60){
      // No data for this asset yet -- ask the bot to load it with the SAME
      // engine as the default asset (stream + history), then keep polling.
      if(!odRequested) ensureAssetData();
      else if(Date.now() > odDeadline){
        odMode = false;
        showOverlayError("No candle data",
          "The on-demand fetch timed out for " + ASSET_CODE + ". Reload the page to retry.");
      }
    }
  } catch(e){ console.error("[Chart] fetch error:", e); }
}

async function fetchLiveTick(){
  try{
    const r = await fetch("/api/last-tick?pair=" + encodeURIComponent(PAIR_NAME) + tfQuery(), {cache:"no-store"});
    if(!r.ok) return;
    const d = await r.json();
    if(d.status === "OK" && d.time && d.open){
      const t = Number(d.time);
      const tick = {
        t: t, open: Number(d.open), high: Number(d.high),
        low: Number(d.low), close: Number(d.close)
      };
      if(t > 0 && tick.open > 0 && candles.length > 0){
        const last = candles[candles.length - 1];
        if(t === last.t){
          last.high = Math.max(last.high, tick.high);
          last.low = Math.min(last.low, tick.low);
          last.close = tick.close;
        } else if(t > last.t){
          candles.push(tick);
        }
        // BadiCharts handles both cases: in-place update of the forming
        // candle and appending a new one, and ignores stale/late ticks.
        if(chart){
          chart.update({time: t, open: tick.open, high: tick.high,
                        low: tick.low, close: tick.close});
        }
        updatePriceHeader();
      }
    }
  } catch(e){}
}

// ===== boot =====
// If the library tag fails, surface it immediately instead of an endless spinner.
window.addEventListener("load", () => {
  if(typeof window.BadiCharts !== "function" && typeof window.BadiChartsWebGL !== "function"){
    showOverlayError("Chart library failed to load",
      "BADI-CHARTS-V2 (chart-webgl.js) could not be fetched from the CDN. Check the internet connection and reload.");
  }
});
// ===== on-demand asset loading (click from the dashboard) =====
function ensureAssetData(){
  if(odRequested) return;
  odRequested = true; odMode = true;
  odDeadline = Date.now() + 150000;
  const box = document.getElementById("overlayBox");
  if(box){
    box.innerHTML = '<div class="spinner play">' + CND_ICON + '</div>'
      + '<p style="font-weight:700;">Fetching candles from broker...</p>'
      + '<p id="odStatusLine" style="font-size:12px;color:#3b82f6;margin-top:6px;">'
      + 'Same engine as the default asset (live stream + history) -- can take up to ~2 minutes.</p>';
  }
  fetch("/api/request-asset?asset=" + encodeURIComponent(ASSET_CODE)
        + "&pair=" + encodeURIComponent(PAIR_NAME), {cache:"no-store"}).catch(function(){});
}
async function pollAssetStatus(){
  if(!odMode) return;
  try{
    const r = await fetch("/api/asset-status?asset=" + encodeURIComponent(ASSET_CODE)
        + "&pair=" + encodeURIComponent(PAIR_NAME), {cache:"no-store"});
    const d = await r.json();
    const line = document.getElementById("odStatusLine");
    if(d.status === "loading" && line) line.textContent = "Loading: " + (d.candles || 0) + " candles so far...";
    else if(d.status === "queued" && line) line.textContent = "Queued -- another asset is still loading...";
    else if(d.status === "error"){
      odMode = false;
      showOverlayError("Fetch failed", (d.error || "unknown error") + " -- reload the page to retry.");
    }
    else if(d.status === "ready" && line) line.textContent = "Loaded " + (d.candles || 0) + " candles -- opening chart...";
  } catch(e){}
}
fetchFullCandles();
pollTfStatus();
// MAX-SPEED polling (unchanged from v9.0):
//   - fetchLiveTick: 50ms (20 ticks/sec) — hot path for the live price.
//   - fetchFullCandles: 500ms for 1M / 2000ms for 5S & 5M — rare full resync;
//     the live tick path handles 99% of updates. BadiCharts.update() is O(1)
//     per tick (batched indicator recompute once per frame), so 20 ticks/sec is cheap.
//   - pollTfStatus: 2s — refreshes the 5S/1M/5M switcher dots.
setInterval(fetchFullCandles, 500);
setInterval(fetchLiveTick, 50);
setInterval(pollTfStatus, 2000);
setInterval(pollAssetStatus, 1500);
</script>
</body>
</html>"""

# == Flask Web Server ==========================================================


def load_digits_config() -> dict:
    """ mt4_digits.json . ."""
    global _digits_config_cache, _digits_config_loaded
    try:
        if DIGITS_CONFIG_FILE.exists():
            mtime = DIGITS_CONFIG_FILE.stat().st_mtime
            if not _digits_config_loaded or _digits_config_cache.get('_mtime', 0) < mtime:
                _digits_config_cache = json.loads(DIGITS_CONFIG_FILE.read_text())
                _digits_config_cache['_mtime'] = mtime
                _digits_config_loaded = True
        elif _digits_config_loaded:
            # —
            _digits_config_cache = None
            _digits_config_loaded = False
    except Exception:
        return {}
    return _digits_config_cache if _digits_config_cache else {}



def _print_payout_table(entries):
    op = sum(1 for e in entries if e.get("open"))
    print(f"\n{Colors.CYAN}{'═'*76}{Colors.RESET}")
    print(f"{Colors.BOLD}  FULL ASSET LIST — PAYOUT % — OPEN/CLOSED{Colors.RESET}")
    print(f"  Total: {len(entries)} | OPEN: {op} | CLOSED: {len(entries)-op} | Domain: {QX_HOST}")
    print(f"{Colors.CYAN}{'─'*76}{Colors.RESET}")
    print(f"  {'ASSET':<20} {'CODE':<15}{'PAYOUT':>7}  STATUS")
    for e in entries:
        nm = ((e.get("name") or "").strip() or e.get("asset") or "?")[:20]
        p = f"{e['payout']}%" if isinstance(e.get("payout"), (int, float)) else "-"
        st = f"{Colors.GREEN}OPEN{Colors.RESET}" if e.get("open") else f"{Colors.RED}CLOSED{Colors.RESET}"
        print(f"  {nm:<20} {(e.get('asset') or '-')[:15]:<15}{p:>7}  {st}")
    print(f"{Colors.CYAN}{'═'*76}{Colors.RESET}\n")


def _resolve_digits(symbol: str, price: float = 0.0) -> int:
    """ .
 
 :
 1) per-asset mt4_digits.json ("overrides")
 2) mt4_digits.json ("global_digits")
 3) ( )
 
 (FIX J):
 - JPY: 3 ()
 - < 0.5: 6 (was 6) — BRLUSD
 - < 1: 5 (was 5)
 - < 5: 5 (was 5)
 - < 10: 4 (was 4)
 - < 50: 4 (was 4)
 - < 100: 3 (was 3)
 - < 1000: 3 (was 2) ← FIX J: 100-1000
 - < 10000: 3 (was 2) ← FIX J
 - >= 10000: 3 (was 2) ← FIX J
 : >= 100 digits=2 (min grid 0.01) — .
 : >= 100 digits=3 (min grid 0.001) — 
 mt4_digits.json.
 """
    sym_upper = symbol.upper()
    # 1) per-asset override
    cfg = load_digits_config()
    if cfg:
        overrides = cfg.get('overrides', {}) or {}
        if sym_upper in overrides:
            try:
                d = int(overrides[sym_upper])
                if 0 <= d <= 8:
                    return d
            except (TypeError, ValueError):
                pass
        # 2) global override
        global_d = cfg.get('global_digits', None)
        if global_d is not None:
            try:
                d = int(global_d)
                if 0 <= d <= 8:
                    return d
            except (TypeError, ValueError):
                pass
    # 3) auto calculation (improved FIX J defaults)
    if "JPY" in sym_upper: return 3
    if price and price > 0:
        if price < 0.5:  return 6
        if price < 1:    return 5
        if price < 5:    return 5
        if price < 10:   return 4
        if price < 50:   return 4
        if price < 100:  return 3
        # FIX J: >= 100 digits=3 ( 2)
        # → (0.001 0.01)
        return 3
    # fallback when no price
    if any(x in sym_upper for x in ["IDR", "COP", "ARS", "NGN", "PKR", "DZD", "EGP", "MXN", "PHP", "INR", "BDT", "ZAR", "BRL"]):
        return 3  # FIX J: was 2
    return 5
SYSTEM_FOLDERS = {"default", "downloads", "mailbox", "signals", "symbolsets", "deleted", "templates", "profiles", "mql4", "logs", "config", "history_backup"}



def _current_period_label() -> str:
    # Subsecond labels
    if IS_SUBSECOND and SUBSECOND_LABEL:
        return SUBSECOND_LABEL
    if PERIOD >= 1440 and PERIOD % 1440 == 0:
        d = PERIOD // 1440
        return f"D{d}" if d > 1 else "D1"
    if PERIOD >= 60 and PERIOD % 60 == 0:
        h = PERIOD // 60
        return f"H{h}" if h > 1 else "H1"
    return f"M{PERIOD}"



def pretty_asset_name(symbol: str, period_label: str = None) -> str:
    if period_label is None:
        period_label = _current_period_label()
    base = symbol
    suffix = ""
    if base.upper().endswith("_OTC"):
        base = base[:-4]
        suffix = " · OTC"
    if len(base) == 6 and base.isalpha():
        pretty = f"{base[:3].upper()}/{base[3:].upper()}{suffix}"
    else:
        pretty = f"{base.upper()}{suffix}"
    return f"({pretty}),{period_label}"

user_home = os.path.expanduser('~')
MT4_CONFIG_FILE = Path("mt4_config.json")
# ===== FIX J: digits — =====
# : " " —
# .
# mt4_digits.json:
# {
# "global_digits": null, // null = ; ( 5)
# "overrides": {
# "USDIDR-OTC": 4,
# "USDPKR-OTC": 5
# }
# }
DIGITS_CONFIG_FILE = Path("mt4_digits.json")
_digits_config_cache = None
_digits_config_loaded = False



class SessionManager:
    def __init__(self): self.state = self._load_state()
    def _load_state(self) -> dict:
        try:
            if SESSION_STATE_FILE.exists(): return json.loads(SESSION_STATE_FILE.read_text())
        except Exception: pass
        return {"last_login": 0, "last_success": False, "failed_auth_count": 0, "email": "", "host": "quotex.com"}
    def _save_state(self):
        try: SESSION_STATE_FILE.write_text(json.dumps(self.state, indent=2))
        except Exception: pass
    def should_force_fresh(self) -> bool:
        if not self.state.get("last_success", False): return True
        if self.state.get("failed_auth_count", 0) >= 2: return True
        if time.time() - self.state.get("last_login", 0) > 7 * 24 * 3600: return True
        return False
    def record_success(self, email: str, host: str = None):
        # FIX K:
        update_dict = {"last_login": time.time(), "last_success": True, "failed_auth_count": 0, "email": email}
        if host: update_dict["host"] = host
        self.state.update(update_dict)
        self._save_state()
        EMAIL_FILE.write_text(email)
    def record_failure(self, error: str):
        self.state["last_login"] = time.time()
        self.state["last_success"] = False
        self.state["failed_auth_count"] = self.state.get("failed_auth_count", 0) + 1
        self._save_state()
    def get_saved_email(self) -> str:
        email = self.state.get("email", "")
        return email if email else (EMAIL_FILE.read_text().strip() if EMAIL_FILE.exists() else "")

    @staticmethod
    def delete_session_file():
        if SESSION_FILE.exists():
            try: SESSION_FILE.unlink(); return True
            except Exception: pass
        return False
    @staticmethod
    def delete_browser_dir():
        browser_dir = Path("browser")
        if browser_dir.exists():
            try: shutil.rmtree(browser_dir, ignore_errors=True); return True
            except Exception: pass
        return False

session_manager = SessionManager()

# ==============================================================================
# v52: دوال جلب وطباعة قائمة العملات من المنصة (instruments/list)
# ==============================================================================



class CandleStore:
    """Thread-safe SQLite-backed candle persistence layer.

    All public methods are safe to call from any thread. A single write
    connection (guarded by a lock) serializes writes; reads use a short-lived
    read-only connection per call.
    """
    def __init__(self, db_path: str):
        self.db_path = db_path
        self._write_lock = _threading.Lock()
        self._write_conn: Optional[_sqlite3.Connection] = None
        # Make sure parent dir exists
        try:
            parent = os.path.dirname(db_path)
            if parent:
                os.makedirs(parent, exist_ok=True)
        except Exception as e:
            pass  # silenced - non-essential diagnostic
        # Init schema on a short-lived connection
        self._init_schema()

    def _init_schema(self):
        try:
            conn = _sqlite3.connect(self.db_path, timeout=10.0, isolation_level=None)
            try:
                conn.execute("PRAGMA journal_mode=WAL;")    # crash-safe, fast writes
                conn.execute("PRAGMA synchronous=NORMAL;")  # safe + fast
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS candles (
                        symbol TEXT NOT NULL,
                        time   INTEGER NOT NULL,
                        open   REAL NOT NULL,
                        high   REAL NOT NULL,
                        low    REAL NOT NULL,
                        close  REAL NOT NULL,
                        volume INTEGER NOT NULL DEFAULT 0,
                        PRIMARY KEY (symbol, time)
                    )
                """)
                conn.execute("""
                    CREATE INDEX IF NOT EXISTS idx_candles_symbol_time
                    ON candles(symbol, time)
                """)
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS gap_state (
                        symbol        TEXT PRIMARY KEY,
                        filled        INTEGER NOT NULL DEFAULT 0,
                        last_fill_at  REAL NOT NULL DEFAULT 0
                    )
                """)
            finally:
                conn.close()
        except Exception as e:
            pass  # silenced - non-essential diagnostic

    # ------------------------------------------------------------------ writes
    def _get_write_conn(self) -> _sqlite3.Connection:
        if self._write_conn is None:
            self._write_conn = _sqlite3.connect(self.db_path, timeout=10.0, isolation_level=None)
            self._write_conn.execute("PRAGMA journal_mode=WAL;")
            self._write_conn.execute("PRAGMA synchronous=NORMAL;")
        return self._write_conn

    def upsert_candles(self, symbol: str, candles: list) -> int:
        """Insert-or-replace a batch of candles for the given symbol.
        Returns the number of rows written."""
        if not candles:
            return 0
        with self._write_lock:
            conn = self._get_write_conn()
            rows = 0
            try:
                conn.execute("BEGIN IMMEDIATE;")
                for c in candles:
                    conn.execute(
                        "INSERT OR REPLACE INTO candles(symbol, time, open, high, low, close, volume) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?);",
                        (symbol, int(c['time']), float(c['open']), float(c['high']),
                         float(c['low']), float(c['close']), int(c.get('volume', 0)))
                    )
                    rows += 1
                conn.execute("COMMIT;")
            except Exception:
                try: conn.execute("ROLLBACK;")
                except Exception: pass
                pass  # silenced - non-essential diagnostic
                return 0
            return rows

    def append_new_candles(self, symbol: str, candles: list, after_time: int = 0) -> int:
        """Append candles whose time > after_time. Existing candles with time
        <= after_time are left untouched (frozen). Returns number of rows
        actually inserted (not the number replaced)."""
        if not candles:
            return 0
        with self._write_lock:
            conn = self._get_write_conn()
            inserted = 0
            try:
                conn.execute("BEGIN IMMEDIATE;")
                for c in candles:
                    t = int(c['time'])
                    if t <= after_time:
                        continue    # frozen - skip
                    cur = conn.execute(
                        "INSERT OR IGNORE INTO candles(symbol, time, open, high, low, close, volume) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?);",
                        (symbol, t, float(c['open']), float(c['high']),
                         float(c['low']), float(c['close']), int(c.get('volume', 0)))
                    )
                    if cur.rowcount > 0:
                        inserted += 1
                conn.execute("COMMIT;")
            except Exception:
                try: conn.execute("ROLLBACK;")
                except Exception: pass
                pass  # silenced - non-essential diagnostic
                return 0
            return inserted

    def set_gap_filled(self, symbol: str, filled: bool = True, at_ts: float = None):
        if at_ts is None:
            at_ts = time.time()
        with self._write_lock:
            conn = self._get_write_conn()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                conn.execute(
                    "INSERT INTO gap_state(symbol, filled, last_fill_at) VALUES (?, ?, ?) "
                    "ON CONFLICT(symbol) DO UPDATE SET filled=excluded.filled, last_fill_at=excluded.last_fill_at;",
                    (symbol, 1 if filled else 0, float(at_ts))
                )
                conn.execute("COMMIT;")
            except Exception:
                try: conn.execute("ROLLBACK;")
                except Exception: pass

    def is_gap_filled(self, symbol: str) -> Tuple[bool, float]:
        """Returns (filled, last_fill_at)."""
        try:
            conn = _sqlite3.connect(self.db_path, timeout=10.0, isolation_level=None)
            try:
                cur = conn.execute(
                    "SELECT filled, last_fill_at FROM gap_state WHERE symbol=?;",
                    (symbol,)
                )
                row = cur.fetchone()
                if row is None:
                    return (False, 0.0)
                return (bool(row[0]), float(row[1]))
            finally:
                conn.close()
        except Exception as e:
            pass  # silenced - non-essential diagnostic
            return (False, 0.0)

    # ------------------------------------------------------------------- reads
    def get_candles(self, symbol: str, limit: Optional[int] = None) -> list:
        """Return all candles for the symbol, sorted by time ascending.
        If limit is given, return only the last `limit` candles."""
        try:
            conn = _sqlite3.connect(self.db_path, timeout=10.0, isolation_level=None)
            try:
                if limit is None:
                    cur = conn.execute(
                        "SELECT time, open, high, low, close, volume FROM candles "
                        "WHERE symbol=? ORDER BY time ASC;",
                        (symbol,)
                    )
                else:
                    # Use a subselect to get the last N rows by time, then sort ascending.
                    cur = conn.execute(
                        "SELECT time, open, high, low, close, volume FROM candles "
                        "WHERE symbol=? ORDER BY time DESC LIMIT ?;",
                        (symbol, int(limit))
                    )
                    rows = cur.fetchall()
                    rows.reverse()
                    return [{
                        'time': r[0], 'open': r[1], 'high': r[2],
                        'low': r[3], 'close': r[4], 'volume': r[5]
                    } for r in rows]
                rows = cur.fetchall()
                return [{
                    'time': r[0], 'open': r[1], 'high': r[2],
                    'low': r[3], 'close': r[4], 'volume': r[5]
                } for r in rows]
            finally:
                conn.close()
        except Exception as e:
            pass  # silenced - non-essential diagnostic
            return []

    def get_max_time(self, symbol: str) -> int:
        """Return the largest candle timestamp stored for the symbol, or 0."""
        try:
            conn = _sqlite3.connect(self.db_path, timeout=10.0, isolation_level=None)
            try:
                cur = conn.execute(
                    "SELECT MAX(time) FROM candles WHERE symbol=?;",
                    (symbol,)
                )
                row = cur.fetchone()
                return int(row[0]) if row and row[0] is not None else 0
            finally:
                conn.close()
        except Exception as e:
            pass  # silenced - non-essential diagnostic
            return 0

    def count(self, symbol: str) -> int:
        try:
            conn = _sqlite3.connect(self.db_path, timeout=10.0, isolation_level=None)
            try:
                cur = conn.execute(
                    "SELECT COUNT(*) FROM candles WHERE symbol=?;",
                    (symbol,)
                )
                row = cur.fetchone()
                return int(row[0]) if row else 0
            finally:
                conn.close()
        except Exception as e:
            pass  # silenced - non-essential diagnostic
            return 0

    def clear_symbol(self, symbol: str) -> int:
        """Delete all candles + gap_state for a symbol (used by full re-fetch)."""
        with self._write_lock:
            conn = self._get_write_conn()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                cur = conn.execute("DELETE FROM candles WHERE symbol=?;", (symbol,))
                deleted = cur.rowcount
                conn.execute("DELETE FROM gap_state WHERE symbol=?;", (symbol,))
                conn.execute("COMMIT;")
                return deleted
            except Exception:
                try: conn.execute("ROLLBACK;")
                except Exception: pass
                return 0


# Module-level singleton (created lazily so the path can be picked once
# after APPDATA is available at runtime).
_CANDLE_STORE: Optional[CandleStore] = None
_CANDLE_STORE_LOCK = _threading.Lock()



def get_candle_store() -> CandleStore:
    """Lazy-init the global CandleStore.

    The DB lives NEXT TO THE SCRIPT / EXE (not in APPDATA) so it is easy to
    bundle with a PyInstaller exe and easy for the user to find / back up.
    - When run as a script: candles.db is created in the script's directory.
    - When frozen with PyInstaller (one-file): candles.db is created in the
      directory the exe runs from (sys.executable's parent).
    """
    global _CANDLE_STORE
    if _CANDLE_STORE is not None:
        return _CANDLE_STORE
    with _CANDLE_STORE_LOCK:
        if _CANDLE_STORE is None:
            # Resolve the directory the script / exe lives in.
            # When frozen with PyInstaller, sys.executable points to the exe
            # and we want the DB next to it (not inside the temp _MEIPASS dir).
            if getattr(sys, 'frozen', False) and hasattr(sys, '_MEIPASS'):
                base_dir = os.path.dirname(os.path.abspath(sys.executable))
            else:
                base_dir = os.path.dirname(os.path.abspath(__file__))
            db_path = os.path.join(base_dir, 'candles.db')
            _CANDLE_STORE = CandleStore(db_path)
        return _CANDLE_STORE


# ==============================================================================
# SECTION 9.1: MT4 WRITER (uses CandleStore instead of JSON snapshots)
# ==============================================================================



def _wipe_guard_ok(key_lower, tok=""):
    """v3.0.28 — فحص قيد المحو (wipe guard) لكاتب مخزن الويب.

    يعيد True = الكتابة مسموحة، False = محجوبة (بيانات قديمة يجب ألا تعود).
      • لا قيد مفعّل للمفتاح → مسموح.
      • القيد مفعّل والكاتب يحمل رمزه (مالك الجلب الجديد) → مسموح والقيد يُرفع.
      • القيد مفعّل وكاتب بلا رمز (بث قديم/refresher/كاتب MT4/باني فريم) →
        محجوب حتى يصل المالك أو تنقضي مهلة الأمان _WEB_WIPE_TTL."""
    g = _WEB_WIPE.get(str(key_lower or ""))
    if not g:
        return True
    tok = str(tok or "")
    if tok and str(g.get("tok") or "") == tok:
        _WEB_WIPE.pop(str(key_lower or ""), None)
        return True
    try:
        expired = (time.time() - float(g.get("ts") or 0.0)) > float(_WEB_WIPE_TTL)
    except Exception:
        expired = True
    if expired:
        _WEB_WIPE.pop(str(key_lower or ""), None)
        return True
    return False



def _wipe_guard_start(key_lower, tok):
    """تفعيل قيد المحو على مفتاح مخزن (يُستدعى من applyHist عند الحفظ)."""
    if not key_lower or not tok:
        return
    _WEB_WIPE[str(key_lower)] = {"tok": str(tok), "ts": time.time()}



async def mt4_gap_filler():
    global GAP_FILL_SUMMARY, GAP_FILL_ACTIVE
    # Skip entirely for subsecond mode — no gap filler for 5s/10s/15s/30s
    if IS_SUBSECOND:
        GAP_FILL_SUMMARY = "GAP FILL: disabled (subsecond mode)"
        GAP_FILL_ACTIVE = False
        return
    total = len(ALL_STREAMING_ASSETS)
    GAP_FILL_SUMMARY = f"GAP FILL: waiting 60s before starting ({total} assets)..."
    await asyncio.sleep(60)
    cycle = 0
    while True:
        cycle += 1
        if not ALL_STREAMING_ASSETS:
            GAP_FILL_SUMMARY = "GAP FILL: no assets to fill"
            GAP_FILL_ACTIVE = False
            await asyncio.sleep(GAP_FILL_REFRESH_INTERVAL)
            continue
        GAP_FILL_ACTIVE = True
        filled_count = 0
        skipped_count = 0
        failed_count = 0
        failed_assets = []
        t0 = time.time()
        for i, asset in enumerate(ALL_STREAMING_ASSETS, 1):
            if not CLIENT or not CLIENT.api:
                GAP_FILL_SUMMARY = f"GAP FILL: ABORTED (connection lost) | {filled_count}/{total} filled | {skipped_count} skipped"
                GAP_FILL_ACTIVE = False
                await asyncio.sleep(5)
                break
            try:
                await MT4_WRITER.fill_gap_once(CLIENT, asset, PERIOD)
                if MT4_WRITER._gap_filled.get(asset.symbol, False):
                    filled_count += 1
                else:
                    skipped_count += 1
                await asyncio.sleep(0.3)
            except Exception:
                skipped_count += 1
                failed_count += 1
                failed_assets.append(asset.symbol)
            # live progress update in banner
            GAP_FILL_SUMMARY = (
                f"GAP FILL c{cycle}: {i}/{total} done | {filled_count} filled | "
                f"{skipped_count} skipped | {failed_count} failed | {time.time()-t0:.1f}s"
            )
        else:
            # loop completed normally (no connection loss break)
            elapsed = time.time() - t0
            fail_str = f" | Failed: {', '.join(failed_assets[:5])}" if failed_assets else ""
            GAP_FILL_SUMMARY = (
                f"GAP FILL c{cycle}: COMPLETE in {elapsed:.1f}s | {filled_count}/{total} filled | "
                f"{skipped_count} skipped{fail_str} | next in {GAP_FILL_REFRESH_INTERVAL}s"
            )
            GAP_FILL_ACTIVE = False
            await asyncio.sleep(GAP_FILL_REFRESH_INTERVAL)
            total = len(ALL_STREAMING_ASSETS)
            continue
        # reached here only on connection loss (break)
        GAP_FILL_ACTIVE = False
        await asyncio.sleep(GAP_FILL_REFRESH_INTERVAL)
        total = len(ALL_STREAMING_ASSETS)


WEB_PUSH_INTERVAL = 30  # seconds between full candle re-push to web dashboard



async def web_candle_refresher():
    """Every 30 seconds: re-fetch full candle history for ALL streaming assets
    and push to the web dashboard so the chart always shows fresh, complete data.
    Uses the same fetch_candles_with_retry path as the initial load.
    Skips assets if connection is down (retries next cycle).
    """
    global GAP_FILL_SUMMARY
    # Wait for initial load to complete before first push
    await asyncio.sleep(35)
    cycle = 0
    while True:
        cycle += 1
        assets = list(ALL_STREAMING_ASSETS)
        total = len(assets)
        if total == 0 or not CONNECTION_ALIVE or CLIENT is None:
            GAP_FILL_SUMMARY = f"WEB PUSH c{cycle}: waiting for connection... (next in {WEB_PUSH_INTERVAL}s)"
            await asyncio.sleep(WEB_PUSH_INTERVAL)
            continue

        pushed = 0
        skipped = 0
        t0 = time.time()
        GAP_FILL_SUMMARY = f"WEB PUSH c{cycle}: refreshing {total} assets..."

        for asset in assets:
            if not CONNECTION_ALIVE or CLIENT is None:
                GAP_FILL_SUMMARY = f"WEB PUSH c{cycle}: ABORTED (connection lost) — {pushed}/{total} pushed"
                skipped = total - pushed
                break
            try:
                candles_count, _ = await fetch_candles_with_retry(
                    asset, max_retries=3, idx=pushed+1, total=total
                )
                if candles_count > 0:
                    try:
                        _web_update_asset(asset, full_resync=True)
                    except Exception:
                        pass
                    pushed += 1
                else:
                    skipped += 1
            except Exception:
                skipped += 1
            # Small delay between assets to avoid hammering the server
            await asyncio.sleep(0.2)

        elapsed = time.time() - t0
        GAP_FILL_SUMMARY = (
            f"WEB PUSH c{cycle}: {pushed}/{total} pushed ({elapsed:.1f}s) | "
            f"{skipped} skipped | next in {WEB_PUSH_INTERVAL}s"
        )
        await asyncio.sleep(WEB_PUSH_INTERVAL)

# ==============================================================================
# WEB SERVER — Live chart dashboard (ap.py style, embedded)
# Runs on http://localhost:8765  — pairs click -> live chart
# ==============================================================================
WEB_SERVER_PORT = 8765
WEB_SERVER_HOST = "127.0.0.1"
AUTO_OPEN_BROWSER = False  # v3.0.1 (أمر المالك: «تغير الشارت بشارت التطبيق») — الشارت
                           # داخل التطبيق نفسه؛ لا متصفح يُفتح وكل شيء آخر كما هو

# Shared candle store for web server (populated by realtime_stream + fetch)
_web_candle_store = {}          # pair_name -> {"candles": [...], "lastUpdate": ms, "digits": int}
_web_candle_lock = threading.RLock()
_web_push_stats = {"total_pushes": 0, "last_push_time": 0, "start_time": time.time()}



async def print_full_asset_list_once(timeout: float = 12.0):
    try:
        if CLIENT is None or CLIENT.api is None:
            return
        if not CLIENT.api.instruments:
            await fetch_instruments_now(timeout)
        for _ in range(2):
            if CLIENT.api.instruments:
                break
            await fetch_instruments_now(timeout)
        entries = _instruments_snapshot()
        if entries:
            _print_payout_table(entries)
        else:
            print(f"{Colors.RED}  [asset_list] تعذر جلب قائمة العملات{Colors.RESET}")
    except Exception as e:
        log_exception("print_full_asset_list_once", e)

# ==============================================================================
# UPDATED ASSET LIST & CANDLE COUNT SETTINGS
# ==============================================================================
# v52: القائمة الثابتة حُذفت — تُملأ تلقائياً في __main__ (العملة الافتراضية USDDZD_otc)
ASSET_LIST = []

TIMEFRAMES = [
    (1,    60,      "M1  - 1 minute",      False),
    (2,    120,     "M2  - 2 minutes",     False),
    (3,    180,     "M3  - 3 minutes",     False),
    (5,    300,     "M5  - 5 minutes",     False),
    (10,   600,     "M10 - 10 minutes",    False),
    (15,   900,     "M15 - 15 minutes",    False),
    (30,   1800,    "M30 - 30 minutes",    False),
    (60,   3600,    "H1  - 1 hour",        False),
    (240,  14400,   "H4  - 4 hours",       False),
    (1440, 86400,   "D1  - 1 day",         False),
    # Subsecond timeframes (aggregated locally from realtime ticks, no history API)
    (1,    5,       "S5  - 5 seconds",     True),
    (1,    10,      "S10 - 10 seconds",    True),
    (1,    15,      "S15 - 15 seconds",    True),
    (1,    30,      "S30 - 30 seconds",    True),
]

PERIOD = 1
PERIOD_SECONDS = 60
# Subsecond mode globals — set when user chooses S5/S10/S15/S30
IS_SUBSECOND = False
SUBSECOND_SECONDS = 0   # 5, 10, 15, or 30
SUBSECOND_LABEL = ""    # "5S", "10S", "15S", "30S"
SUBSECOND_MAX_CANDLES = 500  # v8.1: raised from 200 -> 500 to match SUBSECOND_HISTORY_CANDLES (user asked: keep >=500 5s candles in memory)
SUBSECOND_HISTORY_CANDLES = 500  # fetch up to 500 historical subsecond candles at startup (was 1000, reduced for speed)
# Semaphore to limit concurrent subsecond history fetches (3 at a time, not 41)
# Created lazily on first use to avoid event loop binding issues at import time
_SUBSECOND_FETCH_SEMAPHORE = None
# v8.1: explicit asset-to-asset delay for subsecond mode (user asked: ~1 second between currencies)
SUBSECOND_ASSET_DELAY = 2.0   # v8.3: raised from 1.0 -> 2.0 (server needs more breathing room between assets)
# v8.3: target fewer 1s candles -- the server throttles after ~5 chunks per asset, so 2.0x margin
# was pointless (we'd never reach it anyway). 1.3x targets 3250 1s = enough for 500 5s after dedup.
SUBSECOND_FETCH_MARGIN = 1.3  # v8.3: was 2.0 -- reduced to lower request count per asset
SUBSECOND_MAX_CHUNKS = 5      # v8.3: was 60 -- 5 chunks * 500s = 2500s = exactly 500 5s candles; more is wasted
# v8.3: user explicitly asked -- if the server returns >=85 5s candles from the first chunk, do not
# keep repeating the requests. Accept the server's per-asset history limit and move on.
SUBSECOND_EARLY_EXIT_CANDLES = 85  # stop fetching more chunks once we have >=85 aggregated 5s candles
# v8.3: graceful stop -- after this many consecutive zero-candle assets, the WebSocket is dead.
# Break the startup loop cleanly instead of burning 8 * 30s = 240s in reconnect attempts.
SUBSECOND_MAX_ZERO_STREAK = 3  # was effectively infinite (relied on MAX_RECONNECTS_DURING_FETCH=8)
# v8.4/v8.6: NEW feature for M1 timeframe -- fetch 1s candles first, aggregate
# to 1m, use them as the most granular bridge between the historical 1m fetch
# and the live stream. Disables the old _bridge_fetch_recent_candles for M1.
#
# v8.6 change: switched from 5s aggregation -> 1s aggregation. 1s is the most
# granular source -- if the server's 1s data is continuous, the aggregated 1m
# candle has NO gaps (60 consecutive 1s candles -> 1 perfect 1m candle). With
# 5s aggregation, a missing 5s candle leaves a partial gap in the 1m candle.

# ===== ثوابت m62 المفقودة (منقولة حرفيًا) =====
SESSION_FILE = Path("session.json")
SESSION_STATE_FILE = Path("session_state.json")
EMAIL_FILE = Path("saved_email.txt")
HIST_DEBUG = False
SUBSECOND_HISTORY_SECONDS = 3600
BROWSER_CHUNK_1S = 3000
BROWSER_CHUNK_MIN_CANDLES = 60
HIST_MAX_DAYS = 30
CFG_DIR = os.path.dirname(os.path.abspath(__file__))
DARK = dict(bg="#000000", side="#000000", card="#0A0A0A", border="#1F1F23",
            fg="#FFFFFF", sub="#8A9099", hover="#151518",
            accent="#3B8BFF", g1="#14B8F5", g2="#3B6CF5", good="#22C55E", bad="#EF4444")
LIGHT = dict(bg="#FFFFFF", side="#FFFFFF", card="#F5F7FB", border="#E1E6F0",
             fg="#000000", sub="#5B6B80", hover="#EAEFF8",
             accent="#2563EB", g1="#0EA5E9", g2="#2F5BF0", good="#16A34A", bad="#DC2626")
LOGIN_URL = ""     # يُضبط عند تشغيل خادم الويب (بطاقة الدخول في المتصفح)
SPLASH_URL = ""    # يُضبط عند تشغيل خادم الويب

M1_USE_1S_BRIDGE = True       # set False to fall back to the old M1 bridge fetch
M1_1S_BRIDGE_TARGET = 750     # v8.6: target 1s candles for the bridge (=> ~12 1m candles)
M1_BRIDGE_TIMEOUT = 30        # seconds, bounded wait for the 1s fetch
# v11.0: PARALLEL M1 fetch — user asked why loading takes ~8s instead of 4s.
# The old flow was strictly sequential: 1s bridge fetch (1-2s) -> sleep(1.0s)
# -> historical fetch (2-4s) = 5-8s total. The bridge and the historical fetch
# are INDEPENDENT history/load requests (each response is keyed by its own
# request index in the WS event registry), so they run CONCURRENTLY now.
# Result: total ~= max(bridge, historical) ~= 2.5-4s. Set False to restore the
# legacy sequential flow.
M1_PARALLEL_FETCH = True
# v11.0: M1_INTRA_ASSET_DELAY is now only the STAGGER between starting the
# historical fetch and the bridge fetch inside the parallel coroutine (so we
# never fire 6 history/load requests in the exact same millisecond).
# It is also still used as the sequential inter-step delay in the legacy path.
M1_INTRA_ASSET_DELAY = 0.2    # v11.0: was 1.0 -- now just a stagger in parallel mode
M1_ASSET_DELAY = 1.0          # v8.11: delay between assets in M1 bridge mode (was 0.1s)
# v8.13: cap the bridge to the NEWEST N candles only, then REPLACE matching
# historical candles. User explicitly asked: "نربط 6 شموع الاولى فقط" (only
# bridge the first 6). The max gap between live stream and historical is 5
# candles, so 6 bridge candles guarantee full coverage. The server returns
# a variable count of 1s candles (8/12/13), so we always take the last 6.
M1_BRIDGE_REPLACE_COUNT = 6   # v8.13: only the newest N bridge candles replace historical
# v8.7: TEST MODE -- when True, for M1 timeframe, SKIP the 1000 historical
# 1m fetch entirely and display ONLY the 1s->1m aggregated candles on the chart.
# This lets us verify that the 1s aggregation produces valid 1m candles that MT4
# can render correctly. Once verified, set False to restore the full flow
# (historical 1000 1m + 1s->1m bridge merged).
# v8.10: TEST MODE disabled -- full flow is now active:
#   1) fetch 1s candles -> aggregate to 1m (8-13 bridge candles, no gaps)
#   2) fetch 1000 historical 1m candles via fetch_candles_with_retry
#   3) merge: [1000 historical] + [bridge where ts > last historical ts]
#   4) the bridge fills the 4-5 missing candles between historical and live
# Set to True to re-enter TEST MODE (1s->1m only, no historical fetch).
M1_TEST_1S_ONLY = False       # v8.10: TEST MODE disabled, full flow active
# ===== FIX 4: 1000 ( ) =====
# 500 1000 (4s).
# : workers=5 + chunk=200 ( ) .
INITIAL_CANDLES = 1000
MIN_CANDLES_THRESHOLD = 100
HISTORY_DAYS = 0.75
FETCH_DURATION_SECONDS = int(86400 * HISTORY_DAYS)
# v3.0.38 (أمر المالك: «الشموع لا يجب ان تصل الى 100 بالمية لكي ترسل المنصة فقط
# عندما يصل تحميلها الى 95 بالمية ترسل اوك»): الجلب الموازي (فريم الدقيقة
# get_historical_candles والفريمات _parallel_tf_history) يتوقف وينشر الشموع
# بمجرد جمع ≥95% من الشموع المتوقعة بدل انتظار آخر 5% — الهامش المحفوظ
# (1.15× للأيام / 1.5× لجمع الثواني) يغطي الناقص فيبقى العمق المطلوب كاملًا.
# طريقة 5S الخاصة كما هي حرفيًا بلا لمس (أمر المالك الثابت).
FETCH_SEND_PCT = 0.95
# v9.0: STREAM_POLL_INTERVAL reduced from 0.15s -> 0.05s for fastest possible tick updates.
# This is the loop inside realtime_stream / subsecond_stream that polls CLIENT.api.realtime_candles.
# Lower = faster live tick rendering on the chart.
STREAM_POLL_INTERVAL = 0.05
# v9.0: WRITE_HST_FILES_ENABLED = False — server no longer writes .hst files to disk.
# The web dashboard (Flask) is now the ONLY output channel. This eliminates disk I/O
# overhead and lets the bot run faster. Set to True if you still want HST files (e.g.,
# for MT4 direct loading). When False, asset.write() and MT4_WRITER.write_to_file() are no-ops.
WRITE_HST_FILES_ENABLED = False
# ===== FIX 4: WRITE_INTERVAL = 0.5s 3.0s ( 500ms) =====
WRITE_INTERVAL = 0.5
STALE_DATA_TIMEOUT = 180
STALE_RATIO_TRIGGER = 0.8
# ===== FIX 7: KEEPALIVE_PING_INTERVAL = 5s =====
# : " ".
# 10s (5 workers × 41 )
# keepalive . 5s .
KEEPALIVE_PING_INTERVAL = 5
RECONNECT_CHECK_INTERVAL = 1
RECONNECT_BASE_DELAY = 2
RECONNECT_MAX_DELAY = 30
STATUS_REFRESH_INTERVAL = 0.5
# ===== FIX 7: watchdog =====
# .
# STALE_MESSAGE_TIMEOUT=45s + STALE_WATCHDOG_INTERVAL=5s
# => latency = 45-50s ( )
# FIX 7: STALE_MESSAGE_TIMEOUT=20s + STALE_WATCHDOG_INTERVAL=3s
# => latency = 20-23s ( ~2x)
STALE_MESSAGE_TIMEOUT = 20
STALE_WATCHDOG_INTERVAL = 3  # 3s (was 5s)
ENGINEIO_PING_INTERVAL = 20  # "2" (engine.io ping) 20s — Socket.IO EIO=3
# ===== FIX 4: 4s 1000 =====
# ( 4s 1000 ):
# max_workers=5, chunk=period*200 (12000s), delay=0.1s
# : :
# - FETCH_ASSET_DELAY (0.1s)
# - workers ( FIX 3)
# - exponential backoff retry ( FIX 3)
# - main loop ( FIX 3)
# : 4s + ( FIX 1+2 )
FETCH_MAX_WORKERS = 5          # 5 workers (reverted — 10 caused connection drops)
FETCH_CHUNK_SIZE = 200         # 200 candles per batch (reverted)
FETCH_BATCH_DELAY = 0.1        # 0.1s between batches (reverted)
FETCH_ASSET_DELAY = 0.1        # 0.1s between assets (reverted)
# ===== FIX 7: cooldown — =====
FETCH_COOLDOWN_EVERY = 0       # 0 =
FETCH_COOLDOWN_DURATION = 0.0  # 0 =
FETCH_TIMEOUT = 30             # 30s per batch (reverted)
RETRY_BACKOFF_BASE = 2         # exponential backoff base
RETRY_BACKOFF_MAX = 15         # max delay between retries (reverted)
MAX_FETCH_RETRIES = 5          # 5 attempts (reverted)

MAX_RECONNECTS_DURING_FETCH = 8
# ===== FIX L1: gap fill 120 () 20 =====
# : " "
# 20 (20 ) 20 — .
# 120 () /.
GAP_FILL_CANDLES = 10  # fetch 10 recent candles to replace incomplete ones
# ===== FIX L1: 5 ( ) =====
# : _gap_filled = True => .
# : GAP_FILL_REFRESH_INTERVAL .
GAP_FILL_REFRESH_INTERVAL = 300  # 5

# ==============================================================================
# ===== WEB_BRIDGE FETCH (سد فجوة 4-5 شموع بين التاريخي والبث المباشر) =====
# ==============================================================================
# المشكلة: بعد انتهاء الجلب التاريخي (الذي يستغرق 5-15 ثانية)، يكون البث قد بدأ
#   لكن الخادم يؤجل إرسال ticks بسبب ضغط طلبات history/load. النتيجة: فجوة 4-5 شموع.
# الحل: بعد اكتمال الجلب التاريخي، اطلب آخر شموع تنتهي عند time.time() الحالي
#   (وليس T0). هذا يملأ الفجوة بين آخر شمعة تاريخية وأول شمعة بث مباشر.
# الأمان:
#   - BRIDGE_FETCH_ENABLED=False يُعطّل الميزة فوراً دون أي تأثير جانبي
#   - كل الأعمدة محاطة بـ try/except (الخطأ لا يُكسر الجلب التاريخي)
#   - Semaphore يمنع إرهاق الخادم بطلبات جسر متزامنة
#   - يستخدم get_candles الموجودة (دالة مُجرّبة وآمنة)
BRIDGE_FETCH_ENABLED = True       # مفتاح التشغيل/الإيقاف الرئيسي
BRIDGE_FETCH_CANDLES = 15         # عدد الشموع لجلب الجسر (يكفي لفجوة كبيرة + هامش أمان)
BRIDGE_FETCH_TIMEOUT = 20         # مهلة الجلب الجسري (ثانية) — زادت من 15 إلى 20
BRIDGE_FETCH_SEMAPHORE_LIMIT = 2  # أقصى عدد طلبات جسر متزامنة (لمنع إرهاق الخادم)
_BRIDGE_FETCH_SEMAPHORE = None    # يُنشأ تلقائياً عند أول استخدام (lazy init)

# ===== FIX L2: — =====
# : _is_dst time.altzone/time.timezone
# Windows ( DST
# DST — Africa/Algiers).
# : / HST → MT4.
# : datetime.now().astimezone().utcoffset() ( )
# .
try:
    from datetime import datetime as _dt_naive
    _SYSTEM_TZ_OFFSET = int(_dt_naive.now().astimezone().utcoffset().total_seconds())
except Exception:
    _SYSTEM_TZ_OFFSET = -time.timezone  # fallback ( )
# ===== " " : =====
# :
# LOCAL_TZ_OFFSET_SECONDS = 3600 # UTC+1 ( )
# LOCAL_TZ_OFFSET_SECONDS = 0 # UTC ( )
# LOCAL_TZ_OFFSET_SECONDS = 7200 # UTC+2 ( )
# LOCAL_TZ_OFFSET_SECONDS = 10800 # UTC+3 ( )
# None .
LOCAL_TZ_OFFSET_SECONDS = None  # None = _SYSTEM_TZ_OFFSET


# ==============================================================================
# SECTION 14: نظام الاستقرار من m62 (منقول حرفيًا — يحرس المحرك والذاكرة والخيوط)
# ==============================================================================


# ===== بديل Qt خفيف لمحافظ الاستقرار (نفس واجهة QObject/QTimer بخيوط بايثون) =====
class QObject:
    """بديل QObject: لا يحتاج تطبيق Qt — دورة حياة عبر garbage collector العادي."""
    def __init__(self, parent=None):
        self._qt_children = []
        self._destroyed = False
        if parent is not None:
            try: parent._qt_children.append(self)
            except Exception: pass
    def deleteLater(self):
        self._destroyed = True

class QTimer:
    """بديل QTimer بخيط داعي: start(ms) / stop() / setInterval — نفس الاستعمال."""
    def __init__(self, owner=None):
        self._owner = owner
        self._interval_ms = 0
        self._thread = None
        self._stop_evt = threading.Event()
        self._callback = None
        self._single = False
    def setInterval(self, ms):
        self._interval_ms = int(ms)
    def timeout(self):
        # واجهة توافقية: نستدعي connect يدويًا في الأصناف
        class _Sig:
            def __init__(self, timer): self._t = timer
            def connect(self, fn): self._t._callback = fn
        if self._callback is None:
            self._sig = _Sig(self)
            return self._sig
        return self._sig
    def start(self, ms=None):
        if ms is not None: self._interval_ms = int(ms)
        self.stop()
        self._stop_evt = threading.Event()
        iv = max(0.05, self._interval_ms / 1000.0) if self._interval_ms else 1.0
        def _run():
            while not self._stop_evt.wait(iv):
                try:
                    if self._callback:
                        self._callback()
                    if self._single:
                        break
                except Exception:
                    pass
        self._thread = threading.Thread(target=_run, daemon=True,
                                        name=f"QTimerShim-{id(self):x}")
        self._thread.start()
    def stop(self):
        self._stop_evt.set()
        self._thread = None
    def setSingleShot(self, single):
        self._single = bool(single)



# ===== (من m62) مسار سجل الأعطال لنظام الاستقرار =====
LOG = os.path.join(CFG_DIR, "crash.log")


_STABILITY_DEFAULTS = {
    "enabled": True,          # master switch (env BADI_STABILITY=off wins)
    "stall_detect": True,    # event-loop stall heartbeat + window counter
    "memory_watch": True,    # RAM levels (needs psutil — silently skipped otherwise)
    "engine_watch": True,    # asyncio engine thread liveness
    "engine_restart": True,  # the ONE guarded relaunch per session
    "thread_watch": True,    # named daemon thread census
    "report": True,          # stability_report.json every 10 minutes
    "report_minutes": 10,
    "stall_seconds": 3.0,    # a beat gap above this = one blocked event loop
    "stall_window": 3600,    # sliding window (seconds) for the stall counter
    "ram_warn": 0.80,
    "ram_act": 0.88,
    "ram_critical": 0.95,
    "crash_log_max": 256 * 1024,
}


def _stability_config() -> dict:
    """Read stability.json — a missing/broken file keeps the defaults (fail-open)."""
    cfg = dict(_STABILITY_DEFAULTS)
    try:
        if os.environ.get("BADI_STABILITY", "").lower() in ("off", "0", "no", "false"):
            cfg["enabled"] = False
            return cfg
        p = os.path.join(CFG_DIR, "stability.json")
        if os.path.exists(p):
            with open(p, "r", encoding="utf-8") as fh:
                user = json.load(fh)
            if isinstance(user, dict):
                for k in cfg:
                    if k in user:
                        try:
                            cfg[k] = type(cfg[k])(user[k])
                        except Exception:
                            pass
    except Exception:
        pass
    return cfg



def _badi_ram_trim(floor=1500, keep=8):
    """v3.0.81 (أمر المالك: «مستحيل يغلق وحده رغم انه يتعرض لضغط كبير»): عند
    ضغط الذاكرة تُقصّ مخازن شموع الفريمات غير النشطة — العملة/الفريم الحي
    والمخازن الأحدث (8) تبقى كاملة والبقية تُقلَّص إلى أرضية صغيرة. سياسة
    مخزن فقط: لا دالة جلب/إرسال محمية تُلمس؛ فريم قُصّ وعاد إليه المستخدم
    يُعاد جلبه بالطريقة المباشرة نفسها كأنه أول تبديل."""
    freed = 0
    try:
        bridge = globals().get("BRIDGE")
        cur = getattr(bridge, "_cur", None) or (None,)
        acode = str(cur[0] or "").strip()
        atf = 60
        try:
            atf = int(cur[1]) if (len(cur) > 1 and cur[1]) else 60
        except Exception:
            atf = 60
        apair = ""
        try:
            if acode:
                apair = str(_web_pair_name(acode) or "")
        except Exception:
            apair = ""
        akey_tf = (apair.lower() + "|" + str(atf)) if apair else ""
        with _TF_BG_LOCK:
            items = []
            for k, cs in list(_TF_CANDLES.items()):
                try:
                    if not cs:
                        continue
                    if acode and str(k[0]).lower() == acode.lower() and int(k[1]) == atf:
                        continue
                    items.append((float(cs[-1].get("time", 0) or 0), k, cs))
                except Exception:
                    continue
            items.sort(key=lambda x: x[0], reverse=True)
            for i, (_t, k, cs) in enumerate(items):
                if i < keep or len(cs) <= floor:
                    continue
                freed += len(cs) - floor
                del cs[:len(cs) - floor]
        with _web_candle_lock:
            items = []
            for k, ent in list(_web_tf_store.items()):
                try:
                    cs = (ent or {}).get("candles") or []
                    if not cs:
                        continue
                    if akey_tf and str(k).lower() == akey_tf:
                        continue
                    items.append((float(cs[-1].get("time", 0) or 0), k, ent))
                except Exception:
                    continue
            items.sort(key=lambda x: x[0], reverse=True)
            for i, (_t, k, ent) in enumerate(items):
                if i < keep:
                    continue
                cs = ent.get("candles") or []
                if len(cs) <= floor:
                    continue
                freed += len(cs) - floor
                del cs[:len(cs) - floor]
    except Exception:
        pass
    return freed


def _note(msg):
    try:
        with open(LOG, "ab") as f:
            f.write(("[%s] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)).encode("utf-8"))
    except Exception: pass


def qt_safe(label):
    """Decorator: a throwing Qt slot is logged and swallowed — the loop never dies."""
    def deco(fn):
        def wrapped(*a, **kw):
            try:
                return fn(*a, **kw)
            except Exception as e:
                try:
                    log_exception("qt slot: " + str(label), e)
                except Exception:
                    pass
                return None
        return wrapped
    return deco


def _rotate_crash_log(max_bytes: int) -> None:
    """Keep crash.log bounded — past the cap keep only the newest 40%."""
    try:
        p = os.path.join(CFG_DIR, "crash.log")
        if not os.path.exists(p):
            return
        if os.path.getsize(p) <= max_bytes:
            return
        with open(p, "rb") as fh:
            data = fh.read()
        keep = data[int(len(data) * 0.6):]
        with open(p, "wb") as fh:
            fh.write(b"[rotated by the stability governor - older entries dropped]\n")
            fh.write(keep)
    except Exception:
        pass


class _SlidingWindow:
    """Bounded (t, value) sliding window."""

    def __init__(self, span_ms):
        self.span = span_ms
        self.items = []

    def push(self, t, v):
        self.items.append((t, v))
        self.trim(t)

    def trim(self, now=None):
        now = now if now is not None else (self.items[-1][0] if self.items else 0)
        while self.items and now - self.items[0][0] > self.span:
            self.items.pop(0)

    def count(self, now=None):
        self.trim(now)
        return len(self.items)

    def last(self):
        return self.items[-1] if self.items else None


class LoopStallDetector(QObject):
    """A 2s heartbeat counts event-loop stalls; each is logged with thread stacks."""

    def __init__(self, cfg, parent=None):
        super().__init__(parent)
        self._cfg = cfg
        self._beat = QTimer(self)
        self._beat.setInterval(2000)
        self._beat.timeout.connect(self._on_beat)
        self._last = time.monotonic()
        self._stalls = _SlidingWindow(cfg.get("stall_window", 3600) * 1000)
        self._worst = 0.0
        self._stack_on_stall = True
        self._told_crit = False

    def start(self):
        try:
            self._last = time.monotonic()
            self._beat.start()
        except Exception:
            pass

    def shutdown(self):
        try:
            self._beat.stop()
        except Exception:
            pass

    @qt_safe("stall-beat")
    def _on_beat(self):
        now = time.monotonic()
        gap = now - self._last
        self._last = now
        if gap > float(self._cfg.get("stall_seconds", 3.0)):
            self._stalls.push(int(now * 1000), round(gap, 2))
            self._worst = max(self._worst, gap)
            try:
                logmsg(f"[Stability] event loop blocked {gap:.1f}s "
                       f"(window count={self._stalls.count()}, worst={self._worst:.1f}s)")
            except Exception:
                pass
            if self._stack_on_stall:
                self._stack_on_stall = False   # stacks only once per run — never spams
                try:
                    import traceback
                    lines = []
                    for th in threading.enumerate():
                        try:
                            frames = sys._current_frames().get(th.ident)
                            if frames:
                                lines.append(f"--- {th.name} ---")
                                lines += traceback.format_stack(frames)[:12]
                        except Exception:
                            pass
                    if lines:
                        with open(os.path.join(CFG_DIR, "crash.log"), "ab") as fh:
                            fh.write(("\n[%s] event-loop stall %.1fs — thread stacks\n"
                                      % datetime.now().isoformat()).encode())
                            fh.write(("\n".join(lines) + "\n").encode())
                except Exception:
                    pass
            # three stalls in one minute = real pressure: tell once, keep working
            if self._stalls.count(int(now * 1000) - 60000) >= 3 and not self._told_crit:
                self._told_crit = True
                try:
                    logmsg("[Stability] the app felt heavy pressure — it kept working; "
                           "the details are in stability_report.json")
                except Exception:
                    pass

    def snapshot(self):
        try:
            return {"stalls_1h": self._stalls.count(), "worst_stall_s": round(self._worst, 2)}
        except Exception:
            return {"stalls_1h": 0, "worst_stall_s": 0.0}


class MemoryGovernor(QObject):
    """RAM 80/88/95% — ACT runs a full gc + webview cache cleanup; psutil optional."""

    def __init__(self, cfg, backend_ref, parent=None):
        super().__init__(parent)
        self._cfg = cfg
        self._ref = backend_ref          # callable -> Backend or None
        self._beat = QTimer(self)
        self._beat.setInterval(30000)
        self._beat.timeout.connect(self._on_beat)
        self._peak = 0.0
        self._acted = 0
        self._told = False

    def start(self):
        try:
            import psutil  # noqa: F401  (probe only — absence is fine)
            self._beat.start()
        except Exception:
            self._beat.stop()            # no psutil → the governor sleeps forever

    def shutdown(self):
        try:
            self._beat.stop()
        except Exception:
            pass

    @qt_safe("mem-beat")
    def _on_beat(self):
        try:
            import psutil
        except Exception:
            return
        try:
            total = psutil.virtual_memory().total or 1
            frac = psutil.virtual_memory().used / total
            self._peak = max(self._peak, frac)
            if frac >= float(self._cfg.get("ram_critical", 0.95)):
                self._act("critical", frac)
            elif frac >= float(self._cfg.get("ram_act", 0.88)):
                self._act("act", frac)
            elif frac >= float(self._cfg.get("ram_warn", 0.80)):
                if not self._told:
                    self._told = True
                    logmsg(f"[Stability] RAM at {frac*100:.0f}% — watching it closely")
        except Exception:
            pass

    def _act(self, level, frac):
        self._acted += 1
        try:
            import gc
            gc.collect(2)
        except Exception:
            pass
        try:
            be = self._ref() if callable(self._ref) else None
            if be is not None:
                prof = getattr(be, "_web_profile", None)   # set by the governor installer
                if prof is not None:
                    prof.clearHttpCache()
        except Exception:
            pass
        freed = _badi_ram_trim()
        try:
            logmsg(f"[Stability] RAM {frac*100:.0f}% ({level}) — cleaned up "
                   f"(gc + web cache + {freed} inactive-frame candles); "
                   f"the app kept running")
        except Exception:
            pass

    def snapshot(self):
        try:
            return {"ram_peak_pct": round(self._peak * 100, 1), "ram_cleanups": self._acted}
        except Exception:
            return {"ram_peak_pct": 0.0, "ram_cleanups": 0}


class ThreadSupervisor(QObject):
    """Census of the named daemon threads — a missing critical name is logged only."""

    CRITICAL = ("AsyncEngine", "AsyncEngineRelaunched", "AppCandlePoller",
                "AppBridgeMonitor", "QxServerMain")

    def __init__(self, cfg, parent=None):
        super().__init__(parent)
        self._cfg = cfg
        self._beat = QTimer(self)
        self._beat.setInterval(30000)
        self._beat.timeout.connect(self._on_beat)
        self._faults = {}
        self._seen = set()

    def start(self):
        try:
            self._beat.start()
        except Exception:
            pass

    def shutdown(self):
        try:
            self._beat.stop()
        except Exception:
            pass

    @qt_safe("thread-beat")
    def _on_beat(self):
        try:
            names = {th.name for th in threading.enumerate()}
            self._seen |= names
            for want in self.CRITICAL:
                if want in self._seen and want not in names:
                    if self._faults.get(want, 0) == 0:
                        try:
                            logmsg(f"[Stability] thread «{want}» stopped — recorded; "
                                   "the app keeps running")
                        except Exception:
                            pass
                    self._faults[want] = self._faults.get(want, 0) + 1
        except Exception:
            pass

    def snapshot(self):
        try:
            return {"thread_faults": dict(self._faults)}
        except Exception:
            return {"thread_faults": {}}


class EngineSupervisor(QObject):
    """Probes the engine thread every 15s; a dead one gets ONE guarded relaunch per session."""

    def __init__(self, cfg, parent=None):
        super().__init__(parent)
        self._cfg = cfg
        self._beat = QTimer(self)
        self._beat.setInterval(15000)
        self._beat.timeout.connect(self._on_beat)
        self._restarts = 0
        self._last_try = 0.0
        self._max_restarts = 1 if cfg.get("engine_restart", True) else 0
        self._loop_warned = 0

    def start(self):
        try:
            self._beat.start()
        except Exception:
            pass

    def shutdown(self):
        try:
            self._beat.stop()
        except Exception:
            pass

    @qt_safe("engine-beat")
    def _on_beat(self):
        try:
            alive = False
            try:
                alive = bool(async_thread) and async_thread.is_alive()
            except Exception:
                alive = False
            if not alive:
                self._relaunch("engine thread dead")
                return
            # thread alive: is the loop actually turning?
            try:
                loop_ok = bool(ASYNC_LOOP) and ASYNC_LOOP.is_running()
            except Exception:
                loop_ok = True   # an honest "do not know" is not a fault
            if not loop_ok:
                # the thread's while-True recreates the loop itself — give it a
                # minute before warning, then say it once per run
                if self._loop_warned < 4:
                    self._loop_warned += 1
                    if self._loop_warned == 4:
                        try:
                            logmsg("[Stability] the engine loop is not turning — "
                                   "the engine is rebuilding it; if candles stop, "
                                   "restart the app")
                        except Exception:
                            pass
        except Exception:
            pass

    def _relaunch(self, why):
        now = time.monotonic()
        if self._restarts >= self._max_restarts:
            return
        if now - self._last_try < 600:
            return
        self._last_try = now
        self._restarts += 1
        try:
            logmsg(f"[Stability] {why} — relaunching the engine (attempt "
                   f"{self._restarts}/{self._max_restarts})")
        except Exception:
            pass
        try:
            t = threading.Thread(target=start_async_engine, daemon=True,
                                  name="AsyncEngineRelaunched")
            t.start()
            try:
                globals()["async_thread"] = t   # the supervisor now watches the new one
            except Exception:
                pass
            try:
                logmsg("[Stability] engine relaunched — the fetch path itself was not touched")
            except Exception:
                pass
        except Exception as e:
            try:
                log_exception("engine relaunch", e)
            except Exception:
                pass

    def snapshot(self):
        try:
            return {"engine_restarts": self._restarts}
        except Exception:
            return {"engine_restarts": 0}


class StabilityReport(QObject):
    """Writes stability_report.json every report_minutes (uptime, stalls, RAM, restarts)."""

    def __init__(self, cfg, parts, parent=None):
        super().__init__(parent)
        self._cfg = cfg
        self._parts = parts          # {"stall": …, "memory": …, "engine": …, "threads": …}
        self._t0 = time.monotonic()
        self._beat = QTimer(self)
        minutes = max(2, int(cfg.get("report_minutes", 10)))
        self._beat.setInterval(minutes * 60 * 1000)
        self._beat.timeout.connect(self._write)

    def start(self):
        try:
            self._write()   # the first report goes out immediately at boot
            self._beat.start()
        except Exception:
            pass

    def shutdown(self):
        try:
            self._beat.stop()
            self._write()   # and a last one on the way out
        except Exception:
            pass

    HISTORY_MAX = 24   # two hours of five-minute reports — a rolling window

    @qt_safe("report-write")
    def _write(self):
        try:
            up = time.monotonic() - self._t0
            rep = {
                "written_at": datetime.now().isoformat(),
                "uptime_minutes": round(up / 60, 1),
                "stall": self._parts["stall"].snapshot() if "stall" in self._parts else {},
                "memory": self._parts["memory"].snapshot() if "memory" in self._parts else {},
                "engine": self._parts["engine"].snapshot() if "engine" in self._parts else {},
                "threads": self._parts["threads"].snapshot() if "threads" in self._parts else {},
                "python_threads": threading.active_count(),
            }
            try:
                p = os.path.join(CFG_DIR, "crash.log")
                rep["crash_log_bytes"] = os.path.getsize(p) if os.path.exists(p) else 0
            except Exception:
                rep["crash_log_bytes"] = 0
            # read-only engine facts — a missing attribute is simply not reported
            try:
                rep["engine_generation"] = ASYNC_ENGINE_GENERATION
            except Exception:
                pass
            try:
                rep["engine_loop_alive"] = bool(ASYNC_LOOP) and ASYNC_LOOP.is_running()
            except Exception:
                pass
            try:
                rep["live_connection"] = bool(CONNECTION_ALIVE)
            except Exception:
                pass
            # rolling history: the previous reports travel inside the same file
            history = []
            try:
                hp = os.path.join(CFG_DIR, "stability_report.json")
                if os.path.exists(hp):
                    with open(hp, "r", encoding="utf-8") as fh:
                        old = json.load(fh)
                    if isinstance(old, dict) and isinstance(old.get("history"), list):
                        history = old["history"]
            except Exception:
                history = []
            history.append({k: rep.get(k) for k in ("written_at", "uptime_minutes", "stall", "memory")})
            if len(history) > self.HISTORY_MAX:
                history = history[-self.HISTORY_MAX:]
            rep["history"] = history
            with open(os.path.join(CFG_DIR, "stability_report.json"), "w", encoding="utf-8") as fh:
                json.dump(rep, fh, indent=2)
        except Exception:
            pass


def stability_selftest() -> list:
    """BADI_SELFTEST=1 proves the shields hold; production never runs it."""
    out = []
    try:
        if os.environ.get("BADI_SELFTEST", "").lower() not in ("1", "yes", "true", "on"):
            return out
        out.append("selftest: armed")

        # 1) the slot shield must swallow a synthetic fault
        caught = {"v": False}

        @qt_safe("selftest")
        def _boom():
            raise RuntimeError("synthetic governor selftest fault")

        _boom()
        out.append("qt_safe: a synthetic fault was swallowed (the app is alive)")

        # 2) every part answers a snapshot
        try:
            parts = GOVERNOR.snapshot() if "GOVERNOR" in globals() else {}
            for k in sorted(parts):
                out.append("part " + k + ": " + json.dumps(parts[k]))
        except Exception:
            out.append("parts: snapshot failed (recorded, never fatal)")

        # 3) the artifacts are writable
        try:
            for name in ("stability_report.json", "selftest.tmp"):
                p = os.path.join(CFG_DIR, name)
                with open(p, "w", encoding="utf-8") as fh:
                    fh.write("ok")
                os.remove(p)
            out.append("artifacts: writable")
        except Exception:
            out.append("artifacts: NOT writable (recorded, never fatal)")

        # 4) the engine entry point the supervisor relaunches is still there
        try:
            src = start_async_engine
            out.append("engine entry: present and untouched (" + getattr(src, "__name__", "?") + ")")
        except Exception:
            out.append("engine entry: probe failed (recorded)")
    except Exception:
        out.append("selftest: aborted mid-way (never fatal)")
    for line in out:
        try:
            logmsg("[SelfTest] " + line)
        except Exception:
            print("[SelfTest] " + line)
    return out


def install_stability_governor(app, backend_ref):
    """Build the subsystem on one Qt app; .start() before exec, .shutdown() on quit."""
    cfg = _stability_config()
    bundle = {"cfg": cfg, "app": app, "_ref": backend_ref, "parts": {}}

    def part(key, cls, needs=True, extra=None):
        try:
            if not cfg["enabled"] or not needs:
                return
            obj = cls(cfg, parent=app) if extra is None else cls(cfg, extra, parent=app)
            bundle["parts"][key] = obj
        except Exception as e:
            try:
                log_exception("governor part " + key, e)
            except Exception:
                pass

    part("stall", LoopStallDetector, cfg.get("stall_detect", True))
    part("memory", MemoryGovernor, cfg.get("memory_watch", True), extra=backend_ref)
    part("engine", EngineSupervisor, cfg.get("engine_watch", True))
    part("threads", ThreadSupervisor, cfg.get("thread_watch", True))
    part("report", StabilityReport, cfg.get("report", True), extra=dict(bundle["parts"]))

    # (نسخة الويب) لا يوجد webview لـQt — مستوى ACT في MemoryGovernor يعمل
    # على مخازن بايثون مباشرة (_badi_ram_trim) بلا كاش Chromium.


    try:
        _rotate_crash_log(int(cfg.get("crash_log_max", 256 * 1024)))
    except Exception:
        pass

    class _Bundle:
        def __init__(self, b):
            self._b = b

        def start(self):
            for k in ("stall", "engine", "threads", "memory", "report"):
                try:
                    if k in self._b["parts"]:
                        self._b["parts"][k].start()
                except Exception:
                    pass
            try:
                app = self._b["app"]
                app.aboutToQuit.connect(self.shutdown)
            except Exception:
                pass

        def shutdown(self):
            for k in ("stall", "engine", "threads", "memory", "report"):
                try:
                    if k in self._b["parts"]:
                        self._b["parts"][k].shutdown()
                except Exception:
                    pass
            try:
                _rotate_crash_log(int(self._b["cfg"].get("crash_log_max", 256 * 1024)))
            except Exception:
                pass

        def snapshot(self):
            out = {}
            for k, v in self._b["parts"].items():
                try:
                    out[k] = v.snapshot()
                except Exception:
                    out[k] = {}
            return out

    return _Bundle(bundle)


# ══════════════════════════════ Startup ══════════════════════════════
# ==============================================================================
# SECTION 20: FLASK SERVER + API ENDPOINTS
_LOGIN_HTML = """<!DOCTYPE html>
<html lang="ar" dir="rtl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>BadiChartsStudio — تسجيل الدخول</title>
<style>
CSS_HERE
body{min-height:100vh;display:flex;align-items:center;justify-content:center;padding:16px;}
.login-card{width:min(420px,94vw);background:var(--bg-nav);border:1px solid var(--border);
            border-radius:16px;padding:34px 30px;box-shadow:0 18px 60px rgba(0,0,0,.5);}
.logo{display:flex;align-items:center;gap:12px;margin-bottom:8px;justify-content:center;}
.logo svg{flex-shrink:0;}
.brand{font-size:21px;font-weight:800;letter-spacing:.3px;}
.sub{color:var(--text-dim);font-size:12.5px;text-align:center;margin-bottom:26px;line-height:1.8;}
.field{margin-bottom:14px;}
.field label{display:block;font-size:12px;color:var(--text-dim);margin-bottom:6px;font-weight:600;}
.field input{width:100%;background:#0a0e17;border:1px solid var(--border);border-radius:10px;
             padding:11px 13px;font-size:15px;color:var(--text);outline:none;transition:border-color .15s;}
.field input:focus{border-color:var(--blue);}
.btn{width:100%;background:var(--blue);color:#fff;border:none;border-radius:10px;padding:12px;
     font-size:15px;font-weight:700;cursor:pointer;margin-top:8px;transition:background .15s;}
.btn:hover{background:#2563eb;}
.btn:disabled{opacity:.55;cursor:default;}
.status{margin-top:14px;font-size:13px;text-align:center;min-height:20px;color:var(--text-dim);line-height:1.7;}
.status.err{color:var(--red);}
.status.ok{color:var(--green);}
.pin-box{display:none;margin-top:14px;padding:14px;border:1px solid var(--border);border-radius:12px;background:#0a0e17;}
.pin-box.show{display:block;}
.pin-box p{font-size:12.5px;color:var(--text-dim);margin-bottom:10px;line-height:1.7;}
.pin-row{display:flex;gap:8px;}
.pin-row input{flex:1;background:var(--bg-nav);border:1px solid var(--border);border-radius:10px;
               padding:10px 12px;font-size:16px;color:var(--text);outline:none;letter-spacing:2px;}
.pin-row button{background:var(--green);color:#fff;border:none;border-radius:10px;padding:10px 18px;
                font-size:13px;font-weight:700;cursor:pointer;}
.spin{display:inline-block;width:14px;height:14px;border:2px solid rgba(255,255,255,.35);
      border-top-color:#fff;border-radius:50%;animation:rot .7s linear infinite;vertical-align:-2px;margin-inline-start:8px;}
@keyframes rot{to{transform:rotate(360deg)}}
</style>
</head>
<body>
<div class="login-card">
  <div class="logo">
    <svg width="40" height="38" viewBox="-2 -4 68 64" aria-hidden="true"><g fill="none" stroke="#3b82f6" stroke-width="5" stroke-linecap="round"><path d="M10 14V46"/><path d="M10 21H2"/><path d="M10 39H18"/><rect x="24" y="12" width="16" height="32" rx="3" fill="#3b82f6" stroke="none"/><path d="M32 12V0"/><path d="M32 44V54"/><path d="M54 22V54"/><path d="M54 29H46"/><path d="M54 47H62"/></g></svg>
    <div class="brand">BadiChartsStudio <span style="color:var(--text-muted);font-size:12px">Web</span></div>
  </div>
  <div class="sub">سجّل الدخول إلى حساب Quotex لتشغيل الشارت المباشر</div>
  <div class="field">
    <label>البريد الإلكتروني</label>
    <input id="email" type="email" autocomplete="username" placeholder="email@example.com">
  </div>
  <div class="field">
    <label>كلمة المرور</label>
    <input id="password" type="password" autocomplete="current-password" placeholder="••••••••">
  </div>
  <button class="btn" id="loginBtn">دخول</button>
  <div class="status" id="status"></div>
  <div class="pin-box" id="pinBox">
    <p id="pinMsg">أدخل رمز PIN المرسل إلى بريدك الإلكتروني:</p>
    <div class="pin-row">
      <input id="pinInput" inputmode="numeric" placeholder="000000">
      <button id="pinBtn">إرسال</button>
    </div>
  </div>
</div>
<script>
const $ = id => document.getElementById(id);
let pinMode = false;
function setStatus(msg, cls) { const s = $('status'); s.textContent = msg; s.className = 'status ' + (cls||''); }
async function pollPending() {
  // ينتظر إن كانت المنصة تطلب رمز PIN
  try {
    const r = await fetch('/api/pending-input');
    const j = await r.json();
    if (j.waiting && j.kind === 'pin') {
      pinMode = true;
      $('pinBox').classList.add('show');
      $('pinMsg').textContent = j.prompt || 'أدخل رمز PIN المرسل إلى بريدك:';
      setStatus('المنصة تطلب رمز التحقق (PIN)', 'ok');
      return true;
    }
  } catch (e) {}
  return false;
}
setInterval(async () => { if (!pinMode) await pollPending(); }, 1500);
$('loginBtn').addEventListener('click', async () => {
  const email = $('email').value.trim(), password = $('password').value;
  if (!email || !password) { setStatus('أدخل الإيميل وكلمة المرور', 'err'); return; }
  $('loginBtn').disabled = true;
  setStatus('جاري الاتصال بالمنصة… قد يستغرق حتى دقيقة', 'ok');
  try {
    const r = await fetch('/api/login', {method:'POST', headers:{'Content-Type':'application/json'},
                                         body: JSON.stringify({email, password})});
    const j = await r.json();
    if (j.status === 'OK') { setStatus('تم الاتصال بنجاح! جاري فتح الشارت…', 'ok'); location.href = '/'; }
    else if (j.status === 'PIN') { await pollPending(); }
    else if (j.status === 'STARTED') {
      // الاتصال يجري في الخلفية — استطلع الحالة حتى تكتمل
      setStatus('جاري الاتصال بالمنصة…<span class="spin"></span>', 'ok');
      const poll = setInterval(async () => {
        try {
          const s = await (await fetch('/api/login-status')).json();
          if (await pollPending()) { clearInterval(poll); return; }   // PIN مطلوب
          if (s.success) { clearInterval(poll); setStatus('تم الاتصال بنجاح! جاري فتح الشارت…', 'ok'); location.href = '/'; }
          else if (!s.started) { clearInterval(poll); setStatus('انتهت المحاولة — أعد المحاولة', 'err'); $('loginBtn').disabled = false; }
        } catch (e) {}
      }, 2000);
    }
    else { setStatus('فشل الدخول: ' + (j.error || 'خطأ غير معروف'), 'err'); $('loginBtn').disabled = false; }
  } catch (e) { setStatus('خطأ في الاتصال بالسيرفر: ' + e, 'err'); $('loginBtn').disabled = false; }
});
$('pinBtn').addEventListener('click', async () => {
  const code = $('pinInput').value.trim();
  if (!code) return;
  try {
    await fetch('/api/submit-input', {method:'POST', headers:{'Content-Type':'application/json'},
                                      body: JSON.stringify({kind:'pin', value: code})});
    $('pinBox').classList.remove('show'); pinMode = false;
    setStatus('تم إرسال الرمز — جاري إكمال الدخول…', 'ok');
  } catch (e) { setStatus('خطأ: ' + e, 'err'); }
});
$('password').addEventListener('keydown', e => { if (e.key === 'Enter') $('loginBtn').click(); });
</script>
</body>
</html>
"""


# ==============================================================================
_login_state = {"started": False, "success": False, "error": "", "started_at": 0.0,
                "pin_required": False}
_login_lock = threading.Lock()

# ==============================================================================
# ===== صفحة الاستوديو الحقيقية من m62 (نقل حرفي — المرحلة 9) =====
# STUDIO_HTML + BRIDGE_PRE + BRIDGE_POST + build_embedded_html
# ==============================================================================
STUDIO_HTML = r'''<!DOCTYPE html>
<html lang="en" dir="ltr">
<head>
<meta charset="UTF-8"/>
<!-- ═══ BSE Layer 3 — OS Isolation / JS Network Broker (enforced by the engine itself):
     the page may load code and modules ONLY from the chart/editor CDN, may connect to
     NOTHING else (connect-src has no other host — fetch/XHR/WebSocket to any other
     origin are rejected by Chromium even if user code escaped the sandbox), and may
     never submit forms or load plugins. Inline scripts/styles stay allowed (the app's
     own page is inline); 'unsafe-eval' is required by compileScript (new Function) and
     the editor — it weakens only the EVAL layer, never the network layer below; workers
     stay blob-only for the editor. ═══ -->
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'self' 'unsafe-inline' 'unsafe-eval' https://cdn.jsdelivr.net blob:; style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; img-src 'self' data: blob:; font-src https://cdn.jsdelivr.net data:; connect-src 'self' https://cdn.jsdelivr.net; worker-src 'self' blob:; child-src 'self' blob:; base-uri 'none'; form-action 'none'; object-src 'none'"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<meta name="color-scheme" content="dark"/>
<link rel="icon" href="data:,"/>
<title>Chart Studio — Chart + Indicator Editor & Drawing Tools</title>
<!-- ═══ BADI-CHARTS-V2 v2.38.2 chart library — the WebGL edition IS the full library (one file, loaded instead of chart.js) ═══ -->
<script src="https://cdn.jsdelivr.net/gh/salahbadi19/BADI-CHARTS-V2@v2.38.2/chart-webgl.js"></script>
<!-- ═══ Monaco code editor — lazy-loaded on first editor open (light startup) ═══ -->
<style>
:root{
  --bg:#0b0e14; --panel:#0e1015; --panel2:#0d1117; --panel3:#131722;
  --border:#1c2030; --border2:#2a2e39; --text:#cfd2da;
  --accent:#0ea5e9; --accent-h:#38bdf8; --accent-t:#7dd3fc;
  --acc-soft:rgba(14,165,233,.12); --acc-bd:rgba(14,165,233,.5);
  --t-bright:#e4e4e7; --t-mid:#a1a1aa; --t-dim:#71717a; --t-dim2:#52525b;
  --t-dim3:#3f3f46; --btn-bg:#1e222d; --ok-soft:rgba(16,185,129,.25);
  --violet:#a78bfa; --ok:#34d399; --err:#f87171;
  --sbar:#2e333c; --sbar-h:#454b56;
}
*{box-sizing:border-box;margin:0;padding:0}
html,body{height:100%}
body{background:var(--bg);color:var(--text);font-family:system-ui,-apple-system,"Segoe UI",Tahoma,Arial,"Nirmala UI","Noto Sans Bengali","Noto Sans Devanagari","Noto Nastaliq Urdu","Jameel Noori Nastaleeq",sans-serif;font-size:14px;overflow:hidden}
button{font-family:inherit;cursor:pointer;border:0;background:none;color:inherit}
select{font-family:inherit}
svg{vertical-align:middle;flex-shrink:0}
[hidden]{display:none!important}
.mono{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,"Courier New",monospace}
.grow{flex:1}
.op70{opacity:.7}
::-webkit-scrollbar{width:6px;height:6px}
::-webkit-scrollbar-track{background:transparent}
/* Thin smooth scrollbar like the editor bar — no thick borders (user request) */
::-webkit-scrollbar-thumb{background:var(--sbar);border-radius:3px}
::-webkit-scrollbar-thumb:hover{background:var(--sbar-h)}
::-webkit-scrollbar-corner{background:transparent}

#app{display:flex;flex-direction:column;height:100vh}

/* ═══ Top bar ═══ */
.topbar{position:relative;display:flex;height:48px;flex-shrink:0;align-items:center;gap:6px;background:var(--panel);border-bottom:1px solid var(--border);padding:0 12px}
.tfs{display:flex;overflow:hidden;border-radius:6px;background:transparent}
/* v3.0.12 (أمر المالك): تصميم أزرار TradingView — بلا إيطارات ولا خلفيات،
   بين كل زرين خط فاصل قصير في الوسط فقط، والفريم النشط بلون التأكيد */
.tf{position:relative;padding:5px 9px;font-size:11px;font-weight:700;background:transparent;color:#a1a1aa;transition:.15s}
.tf:hover{background:var(--btn-bg);color:var(--t-bright)}
.tf.on{background:transparent;color:var(--accent)}
.tf+.tf::before{content:"";position:absolute;left:0;top:50%;transform:translateY(-50%);width:1px;height:12px;background:var(--border2)}
/* Frame-list hide/show arrow (user request): collapses the list and keeps the selected frame visible
   so the user knows where the frames live */
.tf-arrow{display:grid;width:22px;height:22px;flex-shrink:0;place-items:center;border-radius:6px;background:transparent;color:var(--t-dim);transition:.15s}
.tf-arrow:hover{color:var(--t-bright);background:var(--btn-bg)}
.tf-arrow svg{display:block;width:12px;height:12px;transition:transform .18s}
.tf-arrow.on svg{transform:rotate(180deg)}
.tf.tf-hidden{display:none}

/* ═══ Buttons ═══ */
.abtn{display:grid;height:28px;width:28px;place-items:center;border-radius:6px;background:var(--accent);color:#fff;transition:.15s}
.abtn:hover{background:var(--accent-h)}
/* v3.0.12 (أمر المالك): أزرار الشريط العلوي بلا إيطارات — بين الأزرار العريضة
   خط فاصل قصير في الوسط فقط (نفس تصميم TradingView) */
.ibtn{display:grid;height:28px;width:28px;place-items:center;border-radius:6px;background:transparent;color:#a1a1aa;transition:.15s}
header .ibtn.wide+.ibtn.wide{position:relative}
header .ibtn.wide+.ibtn.wide::before{content:"";position:absolute;left:0;top:50%;transform:translateY(-50%);width:1px;height:14px;background:var(--border2)}
.ibtn:hover{color:var(--t-bright);background:var(--btn-bg)}
.ibtn.wide{width:auto;display:inline-flex;align-items:center;gap:6px;padding:0 10px}
.ibtn.wide .btxt{font-size:11.5px;font-weight:700;letter-spacing:.02em;white-space:nowrap}
.ibtn.on{border-color:var(--acc-bd);background:var(--acc-soft);color:var(--accent-h)}
.ibtn.ghost{border:none;background:transparent;color:#71717a}
.ibtn.ghost:hover{background:var(--btn-bg);color:var(--t-bright)}
.ibtn.danger:hover{background:rgba(239,68,68,.1);color:var(--err);border-color:transparent}
.pulse svg{animation:pulse 1.6s ease-in-out infinite}
@keyframes pulse{0%,100%{opacity:1}50%{opacity:.35}}

/* ═══ Main area: chart + editor on the right ═══ */
#main{flex:1;min-height:0;display:flex;flex-direction:column}
#chartPane{display:flex;flex-direction:column;min-width:0;flex:1;min-height:0}
#resizeHandle{display:none}
/* v3.0.15 (تقرير المالك: تشوه الشارت عند تصغير النافذة): كسر «وضع سطح المكتب»
   كان 1024px — عند السحب تحت 1024 كان التخطيط ينقلب رأسيًا فجأة (الشارت يقفز
   إلى 44vh فوق القوائم) فيبدو متشوهًا. النازل إلى 720px يبقي التخطيط الأفقي
   ثابتًا حتى النوافذ الصغيرة جدًا، وتحتها فقط يتفعل وضع الجوال المرتب.
   v3.0.43 (تقرير المالك مع لقطة شاشة: «عندما نصغر شكل التطبيق الشارت لا يبقى
   في مكانه ويصعد الى الاعلى انضر جيدا»): الجذر بالقياس على اللقطة — تحت عرض
   720px كان #chartPane بارتفاع ثابت 44vh (flex-shrink:0): الشارت ينحصر في 44%
   من الارتفاع، ومع المحرر مغلقًا لا شيء يملأ الـ56% الباقية فيصعد شريط الحالة
   ويظهر فراغ أسود أسفل النافذة (بالقياس: شارت 320px وفراغ 359px في نافذة
   443×727). الإصلاح سطر CSS واحد: flex:1 + min-height:0 — الشارت يتمدد ليملأ
   كل الارتفاع المتاح فوق شريط الحالة فيبقى في مكانه مهما صُغّر العرض، وعند
   فتح المحرر يتقاسمان المساحة بالتساوي، ووضع سطح المكتب (عرض ≥720px) كما هو
   حرفيًا، ولا يعتمد أي JS على 44vh القديمة (فحص المصدر كله). */
@media(min-width:720px){
  #main{flex-direction:row}
  #chartPane{height:auto;flex:1}
  #resizeHandle{display:block;width:4px;flex-shrink:0;cursor:col-resize;background:var(--border);transition:background .15s}
  #resizeHandle:hover{background:var(--acc-bd)}
  #editorPane{border-top:0}
}
#chartBar{display:flex;flex-direction:column;height:auto;flex-shrink:0;align-items:stretch;gap:0;background:var(--panel);border-bottom:1px solid var(--border);padding:0 0 4px}
#chartRow{display:flex;flex:1;min-height:0}
/* ═══ Chart area — a single chart (chart splitting removed by user request) ═══ */
#gridHost{position:relative;flex:1;min-width:0;min-height:0;display:grid;gap:5px;padding:5px;background:var(--bg)}
#gridHost[data-n="1"]{grid-template-columns:1fr;grid-template-rows:1fr}
.pane{position:relative;display:flex;flex-direction:column;min-width:0;min-height:0;border:0;border-radius:9px;overflow:hidden;background:var(--bg);cursor:pointer}
/* Panel header (currency-name bar) fully removed — the chart fills the panel now (user request) */
.pane-tf{font-size:9.5px;font-weight:800;color:var(--accent-t);background:var(--acc-soft);border-radius:6px;padding:1px 6px;flex-shrink:0;direction:ltr}
.pane-pay{font-size:9.5px;font-weight:800;color:var(--ok);flex-shrink:0}
.pane-cv{position:relative;flex:1;min-height:0}
.pane-cv canvas{position:absolute;inset:0;display:block;width:100%;height:100%}
/* Go-to-live-edge arrow — the chart pans/zooms freely (like TradingView) so the empty space on the
   right is the "future"; this icon-only arrow appears when the view is away from the live candle
   and snaps it back in one click WITHOUT touching the zoom level (user request) */
.golive{position:absolute;right:78px;bottom:42px;width:30px;height:30px;border-radius:9999px;display:grid;place-items:center;background:var(--bg);border:1px solid var(--border2);color:var(--t-mid);cursor:pointer;z-index:4;padding:0}
.golive:hover{border-color:var(--accent);color:var(--accent-t)}
.golive svg{width:15px;height:15px;display:block}
.golive[hidden]{display:none}
/* Countdown next to the live candle — the native countdown feature of the
   BADI-CHARTS v2.38.2 library, used as-is (owner request): drawn inside the chart with the library's
   own coordinates and adaptive format, with no HTML element and no page-side override */
#libLoading{position:absolute;inset:0;display:grid;place-items:center;background:var(--bg);z-index:5}
.loadbox{display:flex;flex-direction:column;align-items:center;gap:12px}
.spin{height:32px;width:32px;border-radius:9999px;border:2px solid var(--border2);border-top-color:var(--accent-h);animation:spin 1s linear infinite}
@keyframes spin{to{transform:rotate(360deg)}}
.loadtext{font-size:12px;color:var(--t-dim)}
.liberr{display:flex;flex-direction:column;align-items:center;gap:12px;color:var(--t-mid);font-size:13px;text-align:center;padding:0 24px}
.liberr .retry{width:auto;height:32px;padding:0 18px;border-radius:8px;font-size:13px}
/* ═══ v3.0.47 (أمر المالك): «في زر تنزيل الشموع ضع دائرة تحميل تضهر للمستخدم
   انه تم تنزيل الشموع» — دائرة تحميل صغيرة تدور على الزر نفسه من لحظة اختيار
   نوع الملف، وعند تأكيد المحرك أن الملف كُتب تتحول لعلامة صح خضراء (تم
   التنزيل) ثم ترجع لأيقونتها العادية؛ الفشل علامة × حمراء. عناصر عرض فقط —
   بلا مساس للسرفر ولا لمسار الجلب إطلاقًا ═══ */
.dlspin{width:13px;height:13px;border-radius:50%;border:2px solid var(--border2);border-top-color:var(--accent-h);display:inline-block;flex-shrink:0;animation:spin .8s linear infinite}
#dlCandles.dling{pointer-events:none;color:var(--accent-h)}
#dlCandles .dl-ok{color:var(--ok);display:inline-flex;align-items:center}
#dlCandles .dl-err{color:var(--err);display:inline-flex;align-items:center}

/* ═══ v3.0.48 (أمر المالك): «زر حفض المؤشر في شريط المحرر الداخلي خليه يضهر
   تفاعل مثلا يصبح علامة صح لمدة 3 ثواني لكي يعرف انه تم حفضه» — عند الحفظ
   يتحول زر الحفظ لعلامة صح خضراء بحركة pop لمدة 3 ثوانٍ ثم يرجع لأيقونة
   الحفظ. عرض فقط على الزر نفسه — بلا مساس لمسار الحفظ إطلاقًا ═══ */
#saveBtn.save-ok{color:var(--ok)}
#saveBtn .save-ok-ico{display:inline-flex;align-items:center;animation:savpop .28s ease}
@keyframes savpop{from{transform:scale(.4);opacity:0}to{transform:scale(1);opacity:1}}
@media (prefers-reduced-motion: reduce){#saveBtn .save-ok-ico{animation:none}}

/* ═══ Simple info bar under the chart — replacing the removed drawing-toolbar bar ═══ */
.chip{border-radius:6px;padding:2px 8px;font-size:10px;font-weight:700;background:var(--acc-soft);color:var(--accent-t)}
#statusBar{display:flex;height:26px;flex-shrink:0;align-items:center;gap:7px;padding:0 12px;background:var(--panel);border-top:1px solid var(--border);font-size:10.5px;font-weight:600;color:var(--t-dim);user-select:none;white-space:nowrap;overflow:hidden}
#statusBar .grow{flex:1}
/* Fixed user ID BADI-XXXX-XXXX-XXXX — click to copy (user request) */
#stUid{cursor:pointer;font-weight:800;letter-spacing:.04em;color:#3B8BFF}
#stUid:hover{text-decoration:underline}
#stUid.copied{color:var(--ok,#22C55E);text-decoration:none}
.st-dot{width:7px;height:7px;border-radius:999px;background:var(--ok);box-shadow:0 0 6px rgba(34,197,94,.55);flex-shrink:0}
.st-dot.live{animation:stpulse 1.2s ease-in-out infinite}
@keyframes stpulse{0%,100%{opacity:1}50%{opacity:.35}}
.st-sep{color:var(--t-dim3)}
#stConn{color:var(--t-mid)}
#stClock,#stFps,#stTz{color:var(--t-mid)}

/* ═══ Signals — side panel on the RIGHT (history of fired signals, black cards) ═══ */
#sigPane{width:272px;flex-shrink:0;display:flex;flex-direction:column;background:var(--panel);border-right:1px solid var(--border)}
/* Refined header (user request): a real title row with a live dot + a segmented tabs control below */
#sigHead{flex-shrink:0;display:flex;flex-direction:column;gap:7px;padding:8px 10px 9px;border-bottom:1px solid var(--border)}
.sig-hrow{display:flex;align-items:center;gap:7px;min-width:0;height:22px}
#sigDot{width:7px;height:7px;border-radius:50%;flex-shrink:0;background:#22E08A;box-shadow:0 0 7px rgba(34,224,138,.65);animation:sigdot 2.4s ease-in-out infinite}
@keyframes sigdot{0%,100%{opacity:1}50%{opacity:.35}}
@media (prefers-reduced-motion:reduce){#sigDot{animation:none}}
#sigTitle{font-size:11px;font-weight:800;letter-spacing:.12em;text-transform:uppercase;color:var(--t-mid);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
/* Hide button inside the card header — clear border in the button color so it stays clearly visible */
#sigHead .ibtn{width:22px;height:22px;border-radius:6px;color:var(--accent-h);border-color:var(--acc-bd);background:var(--acc-soft)}
#sigHead .ibtn:hover{background:var(--acc-bd)}
/* Fixed open/close card button that never disappears + small red count badge 1 2 3 (user request) */
#sigShow{position:relative;flex-shrink:0}
#sigBadge{position:absolute;top:-4px;inset-inline-end:-4px;min-width:15px;height:15px;border-radius:8px;background:#FF4D5E;color:#fff;font-size:9px;font-weight:800;line-height:15px;text-align:center;padding:0 4px;direction:ltr;font-style:normal;box-shadow:0 1px 4px rgba(0,0,0,.45);pointer-events:none}
/* Signals panel tabs: a segmented control — Signals (running now) + History (finished with their result) — user request */
#sigTabs{display:flex;gap:3px;padding:3px;border-radius:10px;background:var(--panel3);border:1px solid var(--border)}
.sig-tab{flex:1;display:inline-flex;height:21px;align-items:center;justify-content:center;gap:5px;min-width:0;padding:0 10px;border-radius:7px;border:1px solid transparent;background:transparent;color:var(--t-dim);font-size:10px;font-weight:800;letter-spacing:.05em;cursor:pointer;transition:.15s;text-transform:uppercase;overflow:hidden;white-space:nowrap;text-overflow:ellipsis}
.sig-tab b{font-size:9px;opacity:.65;font-weight:800}
.sig-tab:hover{color:var(--t-mid);background:var(--panel2)}
.sig-tab.on{color:var(--accent-h);background:var(--acc-soft);border-color:var(--acc-bd)}
#sigList{flex:1;min-height:0;overflow-y:auto;overflow-x:hidden;display:flex;flex-direction:column;gap:8px;padding:9px}
/* Signal card — refined design: always black + a direction strip on the edge,
   green #22E08A / red #FF4D5E as accents only, border and shadow tinted with the direction color */
.sigcard{--sc:#22E08A;--scbg:rgba(34,224,138,.26);position:relative;flex-shrink:0;border-radius:12px;padding:10px 12px 8px 14px;color:#F2F5F3;cursor:pointer;overflow:hidden;
  background:radial-gradient(120% 90% at 100% 0%,var(--scbg) 0%,transparent 55%),linear-gradient(180deg,#10161A 0%,#070A0C 100%);
  border:1px solid #2b3a35;box-shadow:0 10px 24px -14px rgba(0,0,0,.7);transition:transform .12s,border-color .15s;
  border-color:color-mix(in srgb,var(--sc) 35%,#1b2227);
  box-shadow:0 10px 24px -14px color-mix(in srgb,var(--sc) 70%,#000)}
.sigcard::before{content:"";position:absolute;inset:0 auto 0 0;width:3px;background:var(--sc);opacity:.85}
.sigcard::after{content:"";position:absolute;top:0;left:0;right:0;height:1px;background:linear-gradient(90deg,var(--sc) 0%,transparent 60%);opacity:.5}
.sigcard:hover{border-color:color-mix(in srgb,var(--sc) 55%,#1b2227);transform:translateY(-1px)}
.sigcard.sell{--sc:#FF4D5E;--scbg:rgba(255,77,94,.26)}
.sigcard.pop{animation:sigpop .9s ease-out}
@keyframes sigpop{0%{box-shadow:0 0 0 0 var(--scbg)}100%{box-shadow:0 0 0 14px transparent}}
@media (prefers-reduced-motion:reduce){.sigcard.pop{animation:none}}
.sig-top{display:flex;direction:ltr;align-items:center;justify-content:space-between;gap:8px;margin:0 0 2px}
.sig-badge{display:inline-flex;align-items:center;gap:5px;background:var(--sc);color:#04100A;font-weight:800;font-size:10px;padding:3px 10px;border-radius:999px;letter-spacing:.8px}
.sigcard.sell .sig-badge{color:#1b0407}
.sig-badge svg{width:11px;height:11px}
.sig-res{display:inline-flex;align-items:center;gap:4px;padding:3px 9px;border-radius:999px;font-weight:800;font-size:10.5px;letter-spacing:.5px}
.sig-res svg{width:11px;height:11px}
.sig-res.win{background:rgba(34,224,138,.16);color:#22E08A}
.sig-res.loss{background:rgba(255,77,94,.16);color:#FF4D5E}
/* v3.0.49: علامة النتيجة العائمة فوق بطاقة المؤشر المخصصة في السجل — .sigcard
   positioned أصلاً (relative) فالتموضع المطلق داخل البطاقة آمن */
.sig-res-float{position:absolute;top:9px;left:9px;z-index:2;box-shadow:0 2px 8px rgba(0,0,0,.45)}
.sig-etime{font-size:10.5px;font-weight:700;color:var(--sc);direction:ltr;white-space:nowrap}
/* Card title (user request — needs precision): flags in a clean frame + tighter pair typography
   v3.0.57 (owner order: «يجب ان يضهر العلمين»): the original signals card shows BOTH
   currency flags — aflagWrap() emits .flags-wrap (base flag right on top, quote flag
   left underneath), sized here for the card header to the single flag's 21×13 frame */
.sig-pair{display:flex;align-items:center;gap:8px;font-size:15.5px;font-weight:800;letter-spacing:.3px;margin:6px 0 8px;color:#F2F5F3;white-space:nowrap}
.sig-pair .aflag{width:21px;height:13px;border-radius:3px;box-shadow:0 0 0 1px rgba(255,255,255,.14)}
.sig-pair .flags-wrap{width:33px;height:14px}
.sig-pair .flags-wrap .flag-img{width:21px;height:13px;border-radius:3px;object-fit:cover;box-shadow:0 0 0 1px rgba(255,255,255,.14);border:none}
.sig-rows{border-top:1px solid rgba(255,255,255,.08);padding-top:5px;display:flex;flex-direction:column;gap:1px}
.sig-row{display:flex;justify-content:space-between;align-items:center;gap:8px;padding:3px 0;font-size:10.5px}
.sig-row span{color:#7E8C85;font-size:9px;font-weight:700;letter-spacing:.07em;text-transform:uppercase;flex-shrink:0;display:inline-flex;align-items:center;gap:5px}
.sig-row b{font-weight:700;color:#F2F5F3;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;direction:ltr;text-align:right}
.sig-row .sig-ind{color:#B79CFF;font-weight:700}
.sig-empty{font-size:10.5px;line-height:17px;color:var(--t-dim3);padding:4px 2px}
/* Signals panel hide/show — hide button inside the card header
   and show button on the chart toolbar (next to delete and fit) so it never covers
   any chart button or currency flag, with no forced hiding based on window width */
#sigPane.off{display:none}

/* ═══ Editor pane ═══ */
#editorPane{display:flex;flex-direction:column;min-height:0;flex:1;background:var(--panel2);border-top:1px solid var(--border)}
@media(min-width:720px){#editorPane{flex:0 0 auto}}  /* v3.0.15: نفس كسر 720px */
#tabsRow{display:flex;height:36px;flex-shrink:0;align-items:center;gap:4px;overflow-x:auto;background:var(--panel);border-bottom:1px solid var(--border);padding:0 8px}
.tab{display:flex;height:28px;flex-shrink:0;cursor:pointer;align-items:center;gap:6px;border-radius:6px;padding:0 8px;font-size:11px;background:var(--panel3);color:var(--t-dim);transition:.15s;user-select:none;white-space:nowrap}
.tab:hover{color:var(--t-mid)}
.tab.on{background:var(--panel2);color:var(--text);box-shadow:inset 0 -2px 0 0 var(--accent)}
.dot{width:6px;height:6px;flex-shrink:0;border-radius:9999px;background:var(--t-dim3)}
.dot.on{background:var(--ok)}
.kind{display:flex;flex-shrink:0}
.t-ind{color:var(--accent-t)}
.t-tool{color:var(--violet)}
.t-badi{color:var(--ok)}
.tab.badi{background:color-mix(in srgb,var(--ok) 9%,var(--panel3))}
.tab-x{color:var(--t-dim2);opacity:0;transition:.15s;border-radius:4px;display:flex}
.tab:hover .tab-x{opacity:1}
.tab-x:hover{color:var(--err)}
.dirty{color:var(--accent-h);font-size:9px}
.tab-add{display:grid;height:24px;width:24px;flex-shrink:0;place-items:center;border-radius:6px;color:var(--t-dim)}
.tab-add:hover{background:var(--btn-bg);color:var(--t-bright)}
.tab-add.ed-close{margin-inline-start:auto}
.tab-add.ed-close:hover{background:rgba(239,68,68,.12);color:var(--err)}

.edbar{position:relative;display:flex;height:36px;flex-shrink:0;align-items:center;gap:6px;background:var(--panel);padding:0 8px;border-bottom:1px solid var(--border)}
.edbar.empty{font-size:11px;color:var(--t-dim);padding:0 12px}
.rbtn{display:grid;height:28px;width:28px;place-items:center;border-radius:6px;background:rgba(16,185,129,.15);color:var(--ok);box-shadow:inset 0 0 0 1px rgba(16,185,129,.4);transition:.15s}
.rbtn:hover{background:var(--ok-soft)}
.kindchip{display:grid;height:24px;width:24px;flex-shrink:0;place-items:center;border-radius:6px}
.kindchip.ind{background:var(--acc-soft);color:var(--accent-h)}
.kindchip.tool{background:rgba(139,92,246,.15);color:var(--violet)}
.fname{font-size:11px;color:var(--t-dim)}
.ed-close-end{margin-inline-start:2px}
.ed-close-end:hover{background:rgba(239,68,68,.12);color:var(--err);border-color:transparent}

#codeHost{position:relative;flex:1;min-height:0}
#codeEmpty{display:none;flex:1;place-items:center}
#codeEmpty.show{display:grid}
.empty-new{display:flex;flex-direction:column;align-items:center;gap:8px;border:1px dashed var(--border2);border-radius:10px;padding:16px 24px;font-size:12px;color:var(--t-dim);transition:.15s}
.empty-new:hover{border-color:var(--acc-bd);color:var(--accent-h)}
.code-ta{width:100%;height:100%;resize:none;background:var(--panel2);color:var(--text);border:0;outline:none;padding:12px;font:13px/20px ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;tab-size:2}

/* ═══ Console — drag its header upward to enlarge, hide/show with a button (user request) ═══ */
#consoleBox{display:flex;height:84px;flex-shrink:0;flex-direction:column;background:var(--bg);border-top:1px solid var(--border)}
#consoleBox.min{height:24px!important}
#consoleBox.min #consoleMsgs{display:none}
#consoleHead{display:flex;height:24px;flex-shrink:0;align-items:center;justify-content:space-between;padding:0 12px;font-size:10px;font-weight:700;color:var(--t-dim);cursor:ns-resize;user-select:none}
#consoleBox.min #consoleHead{color:var(--t-mid)}
.chead-btns{display:flex;align-items:center;gap:4px}
#cClear{color:var(--t-dim2);display:flex}
#cClear:hover{color:var(--t-bright)}
#cHide{color:var(--t-dim2);display:flex}
#cHide:hover{color:var(--t-bright)}
#consoleMsgs{flex:1;min-height:0;overflow-y:auto;overflow-x:hidden;padding:0 12px 6px}
.cempty{font-size:10px;color:var(--t-dim3)}
.msg{display:flex;gap:8px;padding:1px 0;font:10.5px/16px ui-monospace,Menlo,Consolas,monospace}
.msg .t{flex-shrink:0;color:var(--t-dim3);direction:ltr}
.msg.err{color:var(--err)}
.msg.ok{color:var(--ok)}
.msg.info{color:var(--t-dim)}
.msg .x{word-break:break-all}

/* ═══ New file modal ═══ */
.modal{position:fixed;inset:0;z-index:100;display:grid;place-items:center;background:rgba(0,0,0,.6);backdrop-filter:blur(2px)}
.modal-card{width:460px;max-width:92vw;background:var(--panel2);border:1px solid var(--border2);border-radius:14px;padding:20px}
.modal-card h3{font-size:15px;color:var(--text);text-align:left}
.modal-desc{margin-top:8px;font-size:12px;line-height:20px;color:var(--t-mid);text-align:left}
.hl{color:var(--accent-h);margin:0 4px;font-size:11px}
.modal-opts{display:grid;grid-template-columns:1fr 1fr;gap:12px;margin-top:16px}
.opt{display:flex;flex-direction:column;align-items:center;gap:8px;border:1px solid var(--border2);border-radius:12px;background:var(--panel3);padding:16px;transition:.15s}
.opt:hover{border-color:var(--acc-bd);background:var(--acc-soft)}
.opt .oicon{color:var(--accent-h);transition:transform .15s}
.opt:hover .oicon{transform:scale(1.1)}
.opt b{font-size:13px;color:var(--accent-t)}
.opt small{font-size:10.5px;line-height:16px;color:var(--t-dim);text-align:center}
.opt:disabled{opacity:.4;cursor:not-allowed}
.nf-lang{display:flex;gap:10px;margin-top:14px}
.nf-lang button{flex:1;display:flex;flex-direction:column;align-items:center;gap:3px;padding:10px;border-radius:10px;border:1px solid var(--border2);background:var(--panel3);color:var(--t-mid);transition:border-color .15s,background .15s,color .15s}
.nf-lang button b{font-size:12.5px;letter-spacing:.02em}
.nf-lang button small{font-size:10px;color:var(--t-dim)}
.nf-lang button:hover{border-color:var(--acc-bd);color:var(--text)}
.nf-lang button.on{border-color:var(--acc-bd);background:var(--acc-soft);color:var(--accent-t)}
.nf-lang button.on b{color:var(--accent-t)}
.nf-name{width:100%;margin-top:12px;padding:10px 13px;border-radius:10px;border:1px solid var(--border2);background:var(--panel3);color:var(--t-bright);font-size:13.5px;font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;outline:none;transition:border-color .15s,box-shadow .15s}
.nf-name:focus{border-color:var(--acc-bd);box-shadow:0 0 0 3px var(--acc-soft)}
.nf-name::placeholder{color:var(--t-dim2)}
/* ── New-file wizard (3 steps) ── */
.modal-card.wz{width:540px;max-width:94vw;padding:18px 20px 16px}
.wz-head{display:flex;align-items:center;gap:12px}
.wz-head h3{flex:1;font-size:16px}
.wz-dots{display:flex;gap:6px;align-items:center}
.wz-dots i{width:8px;height:8px;border-radius:50%;background:var(--border2);transition:.15s}
.wz-dots i.on{background:var(--accent-h);box-shadow:0 0 0 3px var(--acc-soft)}
.wz-x{width:26px;height:26px;border-radius:8px;display:grid;place-items:center;color:var(--t-mid);background:transparent;border:none;cursor:pointer}
.wz-x:hover{background:var(--panel3);color:var(--text)}
.wz-bar{height:3px;border-radius:2px;background:var(--panel3);margin:10px 0 14px;overflow:hidden}
.wz-bar span{display:block;height:100%;width:33.3%;border-radius:2px;background:linear-gradient(90deg,var(--accent),var(--accent-h));transition:width .2s}
.wz-q{font-size:13px;color:var(--t-mid);margin-bottom:10px;text-align:left}
.wz-q b{color:var(--accent-t)}
.wz-note{font-size:11px;line-height:17px;color:var(--t-dim);margin-top:10px;text-align:left}
.modal-opts .opt{padding:20px 14px}
.modal-opts .opt.on{border-color:var(--acc-bd);background:var(--acc-soft)}
.modal-opts .opt.on b{color:var(--accent-t)}
/* ═══ v3.0.51: بطاقة «نوع الشموع» — شبكة 4 أعمدة لكل الأنواع التي تدعمها المكتبة ═══ */
.ct-opts{grid-template-columns:repeat(4,1fr);gap:8px}
.ct-opts .opt{padding:12px 6px;gap:6px}
.ct-opts .opt b{font-size:12px;line-height:16px;text-align:center}
/* ═══ v3.0.39: بطاقة «أدواتي» — صفوف القائمة التي يملؤها المالك من المحرر ═══ */
.mt-list{margin-top:14px;max-height:46vh;overflow:auto;display:flex;flex-direction:column;gap:8px}
.mt-row{display:flex;align-items:center;gap:10px;border:1px solid var(--border2);border-radius:10px;background:var(--panel3);padding:9px 12px}
.mt-row .mt-name{font-size:12.5px;font-weight:700;color:var(--text);flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;text-align:left}
.mt-row .mt-state{font-size:10px;font-weight:700;padding:3px 8px;border-radius:999px;flex-shrink:0}
.mt-state.onchart{background:rgba(34,197,94,.14);color:#22c55e}
.mt-state.offchart{background:var(--btn-bg);color:var(--t-mid)}
.mt-state.missing{background:rgba(239,68,68,.12);color:var(--err)}
.mt-toggle{display:inline-flex;align-items:center;gap:6px;height:26px;padding:0 10px;border-radius:8px;font-size:11px;font-weight:700;flex-shrink:0;transition:.15s;border:1px solid transparent}
.mt-toggle.add{background:var(--accent);color:#fff}
.mt-toggle.add:hover{background:var(--accent-h)}
.mt-toggle.del{background:var(--btn-bg);color:var(--t-mid)}
.mt-toggle.del:hover{background:rgba(239,68,68,.12);color:var(--err);border-color:transparent}
.mt-x{display:grid;height:22px;width:22px;place-items:center;border-radius:6px;background:transparent;color:var(--t-dim);flex-shrink:0;transition:.15s}
.mt-x:hover{background:rgba(239,68,68,.12);color:var(--err)}
.mt-empty{border:1px dashed var(--border2);border-radius:10px;padding:18px 14px;text-align:center;font-size:12px;line-height:20px;color:var(--t-mid)}
.wz-foot{display:flex;align-items:center;gap:10px;margin-top:16px}
.wz-btn{padding:9px 24px;border-radius:10px;font-size:13px;font-weight:700;cursor:pointer;transition:.15s;border:1px solid transparent}
.wz-btn.primary{background:linear-gradient(90deg,var(--accent),var(--accent-h));color:#fff}
.wz-btn.primary:hover{filter:brightness(1.12)}
.wz-btn.primary:disabled{opacity:.45;cursor:not-allowed;filter:none}
.wz-btn.ghost{background:var(--panel3);border-color:var(--border2);color:var(--t-mid)}
.wz-btn.ghost:hover{color:var(--text);border-color:var(--acc-bd)}

/* ═══ Currency strip (chart bar): chips row + a CONTINUOUS scrollbar UNDER the names ═══ */
#chartBar{position:relative}
.cbar-top{display:flex;height:38px;flex-shrink:0;align-items:center;gap:4px;padding:4px 8px 2px}
.achips{display:flex;min-width:120px;flex:1;align-items:center;gap:4px;overflow-x:auto;scrollbar-width:none}
.achips::-webkit-scrollbar{display:none}
.cbtn{display:grid;width:22px;height:22px;flex-shrink:0;place-items:center;border-radius:6px;border:1px solid var(--border2);background:var(--panel3);color:var(--t-dim);transition:.15s}
.cbtn:hover{color:var(--t-bright);background:var(--btn-bg)}
.cbtn:disabled{opacity:.35;cursor:default;background:var(--panel3);color:var(--t-dim)}
/* Mini scrollbar: full strip width under the currency names — stretching to the delete icon */
.achip{display:inline-flex;height:26px;flex-shrink:0;align-items:center;gap:6px;border-radius:7px;border:1px solid var(--border2);background:var(--panel3);padding:0 4px 0 7px;cursor:pointer;transition:.15s}
.achip:hover{border-color:var(--acc-bd)}
/* v3.0.46 (أمر المالك: «العملة التي جنبها ايضا ايطارها السود يكون ازرق لكي تدل على
   انها فتحت»): إطار بطاقة العملة المفتوحة أزرق صريح (#0ea5e9) لا يذوب بجانب
   الإطار الأسود — دلالة واضحة أنها هي المفتوحة، مع نفس خلفية الزرقة الناعمة */
.achip.on{border-color:var(--accent);background:var(--acc-soft)}
.achip b{font-size:11px;letter-spacing:.02em;color:var(--t-bright);white-space:nowrap}
.achip.on b{color:var(--accent-t)}
.apay{font-style:normal;font-size:10px;font-weight:800;color:var(--ok);white-space:nowrap}
/* Market status badge: open/closed next to the payout (user request) — green/red by state */
.amstate{font-style:normal;font-size:9px;font-weight:800;line-height:1;padding:3px 6px;border-radius:6px;flex-shrink:0;white-space:nowrap}
.amstate.open{color:var(--ok);background:rgba(52,211,153,.14)}
.amstate.closed{color:var(--err);background:rgba(248,113,113,.14)}
.amdot{display:inline-block;width:6px;height:6px;border-radius:50%;flex-shrink:0}
.amdot.open{background:var(--ok)}
.amdot.closed{background:var(--err)}
/* Small × inside the currency card — remove the currency from the strip right from the card itself (user request) */
.achip .adel{display:grid;width:15px;height:15px;place-items:center;border-radius:4px;color:var(--t-dim2);flex-shrink:0;transition:.15s}
.achip .adel:hover{color:var(--err);background:rgba(248,113,113,.16)}
.achip .adel svg{display:block;width:8px;height:8px}
.aflag{display:block;width:16px;height:11px;border-radius:2px}
/* Two-flag wrap (from the owner's assets HTML): base flag right and on top, quote flag left underneath */
.flags-wrap{display:inline-flex;position:relative;direction:ltr;width:27px;height:13px;flex-shrink:0}
.flags-wrap .flag-img{position:absolute;top:0;width:16px;height:11px;border-radius:2px;object-fit:cover;
  box-shadow:0 1px 3px rgba(0,0,0,.5);border:1px solid rgba(255,255,255,.2)}
.flags-wrap .flag-base{right:0;z-index:2}
.flags-wrap .flag-quote{left:0;z-index:1}
/* v3.0.58 (owner order: «العلم الجزائري والاعلام الاخرى ضعها فوق العلم الامريكي
   وليس العلم الامريكي فوق العلم الجزائري وفي كل مكان»): when the pair's BASE is
   USD the OTHER flag goes on top — USD/DZD shows DZD above USD, USD/BRL shows
   BRL, USD/EGP shows EGP; EUR/USD keeps EUR on top and non-USD pairs unchanged */
.flags-wrap.flags-flip .flag-base{z-index:1}
.flags-wrap.flags-flip .flag-quote{z-index:2}
.pane-head .flags-wrap{width:30px;height:14px}
.pane-head .flags-wrap .flag-img{width:19px;height:13px}
.aempty{font-size:10.5px;color:var(--t-dim2);white-space:nowrap}

@media(max-width:640px){.tfs,.tf-arrow{display:none}}

/* ═══ Currency list popup (+ button): search + add/remove ═══ */
/* v3.0.27 (أمر المالك): البطاقة أعرض لليمين فقط — مكانها كما هو (نفس top/left): 264px → 320px
   v3.0.29 (أمر المالك): «قلت زد عرضها لكي تكون تلك الاقسام في سطر واحد» — 320px → 362px
   والنمو لليمين فقط كما هو (نفس top:60px وleft:4px حرفيًا) */
#assetMenu{position:absolute;top:60px;left:4px;z-index:70;display:flex;flex-direction:column;width:min(540px,calc(100vw - 24px));max-height:min(520px,calc(100vh - 84px));border-radius:12px;background:var(--panel3);border:1px solid var(--border2);box-shadow:0 16px 34px -14px rgba(0,0,0,.65);overflow:hidden}
/* v3.0.90 (طلب المالك: «صغر طول قائمة العملات قليلا لماذا وضعت طولها طويل جدا»):
   الطول انخفض من 640 إلى 520 بكسل — القائمة نفسها ثابتة الزاوية العلوية اليسرى
   وتتمدد لأسفل ولليمين فقط، والتمرير الداخلي يتكفل بالعملات الباقية */
/* v3.0.88 (طلب المالك): علامة × داخل القائمة نفسها تغلقها — صغيرة بجانب البحث، وبلا إطار حتى تهمس */
.am-x{display:grid;place-items:center;width:24px;height:24px;flex-shrink:0;border:0;border-radius:7px;background:transparent;color:var(--t-dim);cursor:pointer}
.am-x:hover{background:var(--btn-bg);color:var(--t-bright)}
.am-search{display:flex;align-items:center;gap:7px;padding:8px 10px;border-bottom:1px solid var(--border);color:var(--t-dim)}
.am-search input{flex:1;min-width:0;border:0;background:transparent;color:var(--t-bright);font:600 12px/1 inherit;outline:none;font-family:inherit}
.am-search input::placeholder{color:var(--t-dim2)}
#amList{flex:1;min-height:0;overflow-y:auto;overflow-x:hidden;padding:5px}
.am-row{display:flex;width:100%;align-items:center;gap:8px;border:0;background:transparent;border-radius:8px;padding:6px 8px;cursor:pointer;color:var(--t-bright);text-align:left}
.am-row:hover{background:var(--btn-bg)}
.am-row .aflag{width:24px;height:13px;flex-shrink:0}
.am-row b{flex:1;min-width:0;font-size:11.5px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.am-row .apay{font-style:normal;font-size:10px;font-weight:800;color:var(--ok);flex-shrink:0}
.am-tog{display:grid;width:20px;height:20px;flex-shrink:0;place-items:center;border-radius:6px;border:1px solid var(--border2);color:var(--t-dim);cursor:pointer}
.am-tog.on{background:var(--accent);border-color:var(--accent);color:#fff}
.am-tog:hover{border-color:var(--accent)}
/* v3.0.27 (أمر المالك): أقسام قائمة العملات الأربعة — فوركس · كريبتو · سلع · أسهم
   صف شرائح فوق العدّاد: الضغط على قسم يُظهر أصوله فقط، والضغط عليه مجددًا يعيد الكل
   v3.0.29 (أمر المالك): «لا تضع ايطارات بل ضع خط صغير بينهم» — بلا إطارات ولا خلفيات:
   كل قسم نصٌّ فقط (النشط بلون الواجهة) وبين الأقسام خطٌّ فاصل صغير، والصف سطرٌ واحد
   دائمًا (nowrap) بعد توسيع البطاقة */
.am-cats{display:flex;flex-wrap:nowrap;align-items:center;gap:0;padding:7px 10px;border-bottom:1px solid var(--border);white-space:nowrap}
.am-cat{display:inline-flex;align-items:center;gap:5px;border:0;background:transparent;border-radius:8px;padding:4px 7px;color:var(--t-dim);font:700 10.5px/1.15 inherit;font-family:inherit;cursor:pointer;white-space:nowrap;transition:color .12s}
.am-cat:hover{color:var(--t-bright)}
.am-cat.on{color:var(--accent)}
.am-cat b{font-weight:800;font-size:9px;font-style:normal;color:var(--t-dim2)}
.am-cat.on b{color:var(--accent)}
.am-cat-sep{width:1px;height:12px;flex-shrink:0;background:var(--border2);margin:0 2px}
/* مفتوح/مغلق: عدّاد رأس قائمة العملات — أخضر/أحمر بنفس لوني الإشارة المعتمدين */
.am-states{display:flex;gap:6px;align-items:center;padding:6px 10px;border-bottom:1px solid var(--border);font-size:10px}

/* Chart-color pickers (the ⚙ settings card on the chart + the desktop settings panel)
   are the ONLY places chart colors are edited — the side panel is gone (user request). */

</style>
</head>
<body>
<div id="app">

  <!-- ═══ Top bar — timeframes · library ‖ telegram · editor · folder
       The dark/light toggle lives only in the desktop app top bar (user request)
       and live candles always run directly — no play/pause button for the feed.
       The screenshot icon is removed (user request). v3.0.9: the logout button
       is GONE from here (owner: «زر الخروج الذي جنب زر المحرر انزعه لانه يوجد
       اثنين») — the app's own top bar carries the single logout ═══ -->
  <header class="topbar">
    <div class="tfs" id="tfGroup"></div>
          <button id="tfArrow" class="tf-arrow" title="Hide/show the timeframes"></button>
    <span class="grow"></span>
    <button id="webTg" class="ibtn wide" title="Telegram bot — signals, results and history" aria-label="Open the Telegram bot page"></button>
    <!-- ═══ v3.0.51 (owner request): CANDLE TYPE button right next to the Telegram
         bot button — «جنب زر بوت تلجرام ضف زر اختيار اي نوع شموع»: a card lists
         every candle style the v2.38.2 library ships. The pick is applied at once
         to ALL open charts, new panes inherit it, and it is remembered like the
         other UI settings. ═══ -->
    <button id="ctBtn" class="ibtn wide" title="Candle type — choose how the candles are drawn" aria-label="Choose the candle type"></button>
    <!-- ═══ v3.0.39 (owner request): MY TOOLS button right next to the Telegram bot button —
         «ضف زر الادوات جنب زر تلجرام عندما يضغط عليه تضهر اسم الاداة اضافة او حذف من الشارت
         اي اداة يبرمجها يستطيع ان يضيفها في القائمة الان ضع تلك القائمة فارغة المستخدم هو
         لي يملئاها». The list starts EMPTY and is filled ONLY by the owner from the editor
         bar button that appears when the open file is a drawing tool — never automatic. ═══ -->
    <button id="myToolsBtn" class="ibtn wide" title="My tools — add or remove a tool on the chart" aria-label="Open my tools list"></button>
    <!-- ═══ v3.0.38 (owner request): download the OPEN pair's candles — right next to the
         Telegram bot button. A card offers JSON / TXT / CSV and the file is written into the
         app folder BadiCharts/Candles (between the Indicators and Tools folders). The button
         is hidden on the standalone browser page (no file bridge there). ═══ -->
    <button id="dlCandles" class="ibtn wide" title="Download the candles of the open pair — JSON / TXT / CSV" aria-label="Download the candles of the open pair"></button>
    <!-- Indicators button right next to the editor button (user request) -->
    <button id="indBtn" class="ibtn wide" title="Indicators library" aria-label="Open the indicators library"></button>
    <button id="edToggle" class="ibtn wide" title="Open or close the editor" aria-label="Open or close the editor"></button>
    <button id="dirBtn" class="ibtn wide" title="Open the app folder — drop your indicators and tools here" aria-label="Open the app folder"></button>
  </header>

  <div id="main">
    <!-- ═══ Chart pane ═══ -->
    <section id="chartPane">
      <div id="chartBar">
        <div class="cbar-top">
          <!-- User request: one fixed button to open and close the signals card that never disappears + red badge with the UNREAD signal count (clears when the card opens) -->
          <button id="sigShow" class="ibtn" title="Open or close the signals panel" aria-label="Open or close the signals panel"><i id="sigBadge" hidden></i></button>
          <!-- Currency-list open button: next to the two arrows and sized like the signals-card button (user request) -->
          <button id="assetAdd" class="ibtn" title="Add or remove currencies" aria-label="Open the currency list"></button>
          <button id="assetPrev" class="cbtn" title="Scroll the currencies back" aria-label="Scroll back"></button>
          <button id="assetNext" class="cbtn" title="Scroll the currencies forward" aria-label="Scroll forward"></button>
          <div id="assetChips" class="achips"></div>
          <button id="fitBtn" class="ibtn ghost" title="Fit view to all data" aria-label="Fit view"></button>
        </div>
        <div id="assetMenu" hidden>
          <div class="am-search"><span id="amSearchIco"></span><input id="amSearch" type="text" placeholder="Search a currency…" autocomplete="off" spellcheck="false"><button class="am-x" id="amX" type="button" title="Close" aria-label="Close the currency list"></button></div>
          <!-- v3.0.27 (أمر المالك): الأقسام الأربعة داخل البطاقة — فوركس · كريبتو · سلع · أسهم -->
          <div id="amCats" class="am-cats" dir="auto"></div>
          <!-- قرار المالك: كلمتا مفتوح ومغلق بجوار القائمة — عدّاد مختصر أعلى قائمة + وشارة على كل صف -->
          <div id="amStates" class="am-states" dir="auto"></div>
          <div id="amList" class="custom-scroll"></div>
        </div>
      </div>
      <div id="chartRow">
        <!-- ═══ Signals panel on the left side (user request): two tabs — current signals + history ═══ -->
        <aside id="sigPane">
          <div id="sigHead">
            <div class="sig-hrow">
              <i id="sigDot" aria-hidden="true"></i>
              <span id="sigTitle">Signals</span>
              <span class="grow"></span>
              <button id="sigSound" class="ibtn ghost" title="Mute or unmute the signal sounds" aria-label="Toggle signal sounds"></button>
              <button id="sigClear" class="ibtn ghost" title="Clear what this tab shows — the running signals or the saved history" aria-label="Clear signals"></button>
              <button id="sigHide" class="ibtn" title="Hide the signals panel" aria-label="Hide the signals panel"></button>
            </div>
            <div id="sigTabs">
              <button id="sigTabSig" class="sig-tab on" type="button"></button>
              <button id="sigTabHist" class="sig-tab" type="button"></button>
            </div>
          </div>
          <div id="sigList" class="custom-scroll"></div>
        </aside>
        <!-- ═══ Multi-chart grid — each pane works on its own (asset + timeframe) ═══ -->
        <div id="gridHost" data-n="1">
          <div id="libLoading">
            <div class="loadbox">
              <div class="spin"></div>
              <p class="loadtext">Loading the chart library…</p>
            </div>
          </div>
        </div>
      </div>
      <!-- ═══ Simple info bar under the chart: online · timezone · time · FPS (no currency name — user request) ═══ -->
      <div id="statusBar">
        <span id="stBrand" class="mono">BADI STUDIO v2.29.0</span>
        <span class="st-sep">·</span>
        <span id="stDot" class="st-dot"></span><span id="stConn">Connected</span>
        <span class="grow"></span>
        <span id="stTz" class="mono" dir="ltr">UTC—</span>
        <span class="st-sep">·</span>
        <span id="stClock" class="mono">—</span>
        <span class="st-sep">·</span><span id="stFps" class="mono">— FPS</span>
        <span class="st-sep">·</span><span id="stUid" class="mono" dir="ltr">BADI-····-····-····</span>
      </div>
    </section>

    <!-- Editor resize handle -->
    <div id="resizeHandle" title="Drag to resize the editor — double-click to reset"></div>

    <!-- ═══ Editor pane — right side ═══ -->
    <section id="editorPane">
      <div id="tabsRow"></div>

      <div id="edBarFull" class="edbar" hidden>
        <button id="runBtn" class="abtn" title="Run and apply to the chart (Ctrl+Enter)" aria-label="Run"></button>
        <button id="edNewBtn" class="abtn" title="Create a new file — you choose the name and the language" aria-label="New file"></button>
        <button id="saveBtn" class="ibtn" title="Save in browser (Ctrl+S)" aria-label="Save"></button>
        <!-- BADI: encrypt the current indicator into a .badi file + import an encrypted indicator — the key stays inside the app -->
        <button id="badiEnc" class="ibtn" title="Encrypt the indicator — export a .badi file" aria-label="Export the encrypted indicator"></button>
        <button id="badiImp" class="ibtn" title="Import an encrypted indicator (.badi)" aria-label="Import an encrypted indicator"></button>
        <!-- ═══ v3.0.39 (owner request): «عندما يختار المستخدم انشاء اداة بدل مؤشر يضهر زر
             اضافة تلك الاداة الى قائمة الادوات … واذا لم يضفها الى قائمة الادوات عبر ذالك
             الزر لا تضاف تلقائا» — shown ONLY while the open file is a drawing tool;
             pressing it is the ONE manual way a tool enters the MY TOOLS list. ═══ -->
        <button id="edToolList" class="ibtn wide" hidden title="Add this tool to MY TOOLS list" aria-label="Add this tool to my tools list"></button>
        <span id="kindChip" class="kindchip ind"></span>
        <span class="grow"></span>
        <span id="edFileName" dir="ltr" class="mono fname"></span>
        <button id="delBtn" class="ibtn danger" title="Delete file" aria-label="Delete file"></button>
        <button id="edCloseBtn" class="ibtn ed-close-end" title="Close the editor" aria-label="Close the editor"></button>
      </div>
      <div id="edBarEmpty" class="edbar empty">No file selected — pick a file above or create a new one.
        <button id="badiImpEmpty" class="ibtn" title="Import an encrypted indicator (.badi)" aria-label="Import an encrypted indicator"></button></div>

      <div id="codeEmpty"><button id="emptyNew" class="empty-new"></button></div>
      <div id="codeHost" dir="ltr"></div>

      <div id="consoleBox">
        <div id="consoleHead" title="Drag up to enlarge the console — double-click or the arrow button to hide and show">
          <span>Console</span>
          <span class="chead-btns">
            <button id="cClear" title="Clear console" aria-label="Clear console"></button>
            <button id="cHide" title="Hide or show the console — drag the header up to enlarge it" aria-label="Hide or show the console"></button>
          </span>
        </div>
        <div id="consoleMsgs" class="custom-scroll"></div>
      </div>
    </section>
  </div>
</div>

<!-- ═══ New file wizard: 1 type → 2 language → 3 name ═══ -->
<!-- ═══ v3.0.38: بطاقة تنزيل شموع العملة المفتوحة — ثلاث خيارات JSON / TXT / CSV
     (أمر المالك: «المستخدم تعطيه ثلاث خيارات بي اي نسخة مثلا جيسون او تي اكس تي
     او سي اف سي تضهر بطاقة لكي يختار اي نوع ينزلهم») ═══ -->
<div id="dlCandlesModal" class="modal" hidden>
  <div class="modal-card" role="dialog" aria-modal="true" aria-label="Download candles">
    <!-- v3.0.53 (أمر المالك: «ضف علامة اكس في بطاقة زر تنزيل الشموع الى المجلد») —
         × في رأس البطاقة يغلقها، مثل × بطاقة «نوع الشموع» وبطاقة «أدواتي» -->
    <div class="wz-head">
      <h3>Download the candles</h3>
      <button id="dlClose" class="wz-x" title="Close" aria-label="Close"></button>
    </div>
    <p class="modal-desc">The candles of the OPEN pair are saved as a real file in the app folder
      <span class="hl">BadiCharts/Candles</span> — between the Indicators and Tools folders.
      Downloading again overwrites the file with the newest candles. Choose the file type:</p>
    <div class="modal-opts" style="grid-template-columns:1fr 1fr 1fr">
      <button id="dlJson" class="opt"></button>
      <button id="dlTxt" class="opt"></button>
      <button id="dlCsv" class="opt"></button>
    </div>
  </div>
</div>
<!-- ═══ v3.0.51: بطاقة «نوع الشموع» — كل أنواع الشموع التي تدعمها مكتبة
     v2.38.2 (أمر المالك: «ضف زر اختيار اي نوع شموع»)؛ النوع الحالي مُعلَّم
     والاختيار يُطبَّق على كل اللوحات ويُحفظ ═══ -->
<div id="ctModal" class="modal" hidden>
  <div class="modal-card wz" role="dialog" aria-modal="true" aria-label="Candle type">
    <div class="wz-head">
      <h3 id="ctTitle">Candle type</h3>
      <button id="ctClose" class="wz-x" title="Close" aria-label="Close"></button>
    </div>
    <p class="modal-desc" id="ctDesc"></p>
    <div id="ctList" class="modal-opts ct-opts"></div>
  </div>
</div>
<!-- ═══ v3.0.39: بطاقة «أدواتي» — القائمة التي يملؤها المالك بنفسه من المحرر فقط،
     تبدأ فارغة تمامًا وكل أداة فيها تظهر باسمها مع إضافة/حذف من الشارت ═══ -->
<!-- v3.0.40 (أمر المالك): «وبطاقتها ضع فيها ايضا علامة اكس لغلقها» — زر × في رأس
     البطاقة يغلقها بجانب الضغط على الخلفية (نفس × بطاقة معالج الإنشاء wz-x) ═══ -->
<div id="myToolsModal" class="modal" hidden>
  <div class="modal-card" role="dialog" aria-modal="true" aria-label="My tools">
    <div class="wz-head">
      <h3 id="mtTitle">My tools</h3>
      <button id="mtClose" class="wz-x" title="Close" aria-label="Close"></button>
    </div>
    <p class="modal-desc" id="mtDesc"></p>
    <div id="mtList" class="mt-list custom-scroll"></div>
  </div>
</div>
<div id="newModal" class="modal" hidden>
  <div class="modal-card wz" role="dialog" aria-modal="true" aria-label="Create new file">
    <div class="wz-head">
      <h3 id="wzTitle">Create New File</h3>
      <span class="wz-dots" id="wzDots"><i class="on"></i><i></i><i></i></span>
      <button id="wzClose" class="wz-x" title="Close" aria-label="Close"></button>
    </div>
    <div class="wz-bar"><span id="wzBar"></span></div>
    <div class="wz-pane" id="wzPane1">
      <p class="wz-q">What do you want to create?</p>
      <div class="modal-opts">
        <button id="optIndicator" class="opt"></button>
        <button id="optTool" class="opt"></button>
      </div>
    </div>
    <div class="wz-pane" id="wzPane2" hidden>
      <p class="wz-q">Choose the language</p>
      <div class="nf-lang" id="nfLang">
        <button id="nfLangJs" type="button"><b>JavaScript</b><small>.js — runs inside the chart</small></button>
        <button id="nfLangPy" type="button"><b>Python</b><small>.py — desktop engine</small></button>
      </div>
      <p class="wz-note" id="wzLangNote" hidden>Drawing tools run in JavaScript only.</p>
    </div>
    <div class="wz-pane" id="wzPane3" hidden>
      <p class="wz-q">Name your <b id="wzKindLabel">indicator</b></p>
      <input id="nfName" class="nf-name" dir="auto" placeholder="My Indicator" maxlength="40" spellcheck="false" autocomplete="off">
      <p class="wz-note" id="wzNote3">The file opens in the editor right away — indicators run after ▶ Run, drawing tools activate immediately.</p>
    </div>
    <div class="wz-foot">
      <button id="wzBack" class="wz-btn ghost" type="button" hidden>Back</button>
      <span class="grow"></span>
      <button id="wzNext" class="wz-btn primary" type="button" disabled>Continue</button>
    </div>
  </div>
</div>


<!-- Chart colors: NO side panel (user request) — candle/background/grid/border colors
     live ONLY in the main settings card: the desktop ⚙ panel and the on-chart ⚙ card. -->

<noscript>This application requires JavaScript to be enabled in the browser.</noscript>
<script>
"use strict";
/* ═══════════════════════════════════════════════════════════════
   Chart Studio — single self-contained HTML file
   chart + indicator editor and drawing tools on top of BADI-CHARTS-V2 v2.17.1
   No indicator runs automatically — everything waits for the user to press ▶.
   ═══════════════════════════════════════════════════════════════ */

/* ═══ GL gate — WebGL only on a REAL GPU (owner report: heavy chart, GLES3 lines in the
   terminal). Those lines mean Chromium could not get a real GPU context; since the v2.19.2
   WebGL edition such a machine silently rendered every chart frame on the CPU (SwiftShader
   software WebGL). This gate runs once before any chart is built: with a real hardware GL
   renderer nothing changes; on a software/no-GL machine every WebGL request returns null,
   which drives the library's own silent identical Canvas 2D fallback — the same fast path
   the 2D edition always used. (Hardware GPU is now the Chromium default via the startup
   flags; even there a SwiftShader renderer is rejected.) ═══ */
function _badiGLGate() {
  try {
    const c = document.createElement("canvas");
    let gl = null;
    try { gl = c.getContext("webgl2") || c.getContext("webgl") || c.getContext("experimental-webgl") || null; } catch (e) { gl = null; }
    let soft = !gl, r = "";
    if (gl) {
      try {
        const dx = gl.getExtension("WEBGL_debug_renderer_info");
        r = String((dx && gl.getParameter(dx.UNMASKED_RENDERER_WEBGL)) || gl.getParameter(gl.RENDERER) || "");
      } catch (e) { r = ""; }
      const s = r.toLowerCase();
      /* Software renderers only — a real GPU string never matches these */
      soft = !!(s && (s.indexOf("swiftshader") >= 0 || s.indexOf("llvmpipe") >= 0 ||
                      s.indexOf("softpipe") >= 0 || s.indexOf("software") >= 0 ||
                      s.indexOf("basic render") >= 0));
      try { const lc = gl.getExtension("WEBGL_lose_context"); if (lc && lc.loseContext) lc.loseContext(); } catch (e) {}
    }
    if (soft) {
      window.__BADI_GL_MODE = "2d";
      const proto = HTMLCanvasElement.prototype;
      if (!proto.__badiNoGL) {
        proto.__badiNoGL = true;
        const orig = proto.getContext;
        proto.getContext = function (type) {
          try {
            const t = String(type || "").toLowerCase();
            if (t === "webgl" || t === "webgl2" || t === "experimental-webgl") return null;
          } catch (e) {}
          return orig.apply(this, arguments);
        };
      }
      try { console.log("BADI::dbg gl-gate=2d — no hardware GL, Canvas 2D engine (the fast path here)"); } catch (e) {}
    } else {
      window.__BADI_GL_MODE = "gl";
      try { console.log("BADI::dbg gl-gate=gl — WebGL on " + r.trim().slice(0, 60)); } catch (e) {}
    }
  } catch (e) {
    try { window.__BADI_GL_MODE = "gl"; } catch (e2) {}
  }
}
_badiGLGate();

/* ───────────── Helpers ───────────── */
const $ = (id) => document.getElementById(id);
const esc = (s) => String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
/* Messages to the desktop app (bridge gateway — available in embedded mode only) */
function badiSend(cmd, arg) {
  const f = window.__badiSend;
  if (!f) return;
  try { f(cmd, arg); } catch (e) {}
}

/* ───────────── Inline SVG icons (no external icon library) ───────────── */
const ICONS = {
  "mouse-pointer": '<path d="M4.037 4.688a.495.495 0 0 1 .651-.651l16 6.5a.5.5 0 0 1-.063.947l-6.124 1.58a2 2 0 0 0-1.438 1.435l-1.579 6.126a.5.5 0 0 1-.947.063z"/>',
  "lock":      '<rect width="18" height="11" x="3" y="11" rx="2"/><path d="M7 11V7a5 5 0 0 1 10 0v4"/>',
  "dl":        '<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" x2="12" y1="3" y2="15"/>',
  "slash": '<path d="M5 19 19 5"/>',
  "columns": '<rect x="3" y="3" width="18" height="18" rx="2"/><path d="M12 3v18"/>',
  "minus": '<path d="M5 12h14"/>',
  "vline": '<path d="M12 3v18"/>',
  "band": '<path d="M4 7h16"/><path d="M4 17h16"/><path d="M4 12h16" stroke-opacity=".45"/>',
  "square": '<rect x="4" y="4" width="16" height="16" rx="2"/>',
  "arrow-up-right": '<path d="M7 17 17 7"/><path d="M8 7h9v9"/>',
  "percent": '<path d="M19 5 5 19"/><circle cx="6.5" cy="6.5" r="2.5"/><circle cx="17.5" cy="17.5" r="2.5"/>',
  "brush": '<path d="m9.06 11.9 8.07-8.06a2.85 2.85 0 1 1 4.03 4.03l-8.06 8.08"/><path d="M7.07 14.94c-1.66 0-3 1.35-3 3.02 0 1.33-2.5 1.52-2 2.02 1.08 1.1 2.49 2.02 4 2.02 2.2 0 4-1.8 4-4.04a3.01 3.01 0 0 0-3-3.02z"/>',
  "hexagon": '<path d="M21 16V8a2 2 0 0 0-1-1.73l-7-4a2 2 0 0 0-2 0l-7 4A2 2 0 0 0 3 8v8a2 2 0 0 0 1 1.73l7 4a2 2 0 0 0 2 0l7-4A2 2 0 0 0 21 16z"/>',
  "type": '<polyline points="4 7 4 4 20 4 20 7"/><line x1="9" x2="15" y1="20" y2="20"/><line x1="12" x2="12" y1="4" y2="20"/>',
  "move-up-right": '<path d="M13 5h6v6"/><path d="M19 5 5 19"/>',
  "eraser": '<path d="m7 21-4.3-4.3c-1-1-1-2.5 0-3.4l9.6-9.6c1-1 2.5-1 3.4 0l5.6 5.6c1 1 1 2.5 0 3.4L13 21"/><path d="M22 21H7"/><path d="m5 11 9 9"/>',
  "play": '<polygon points="6 3 20 12 6 21 6 3"/>',
  "stop": '<rect x="6" y="6" width="12" height="12" rx="1.5"/>',
  "rotate": '<path d="M21 12a9 9 0 1 1-2.64-6.36L21 8"/><path d="M21 3v5h-5"/>',
  "save": '<path d="M15.2 3a2 2 0 0 1 1.4.6l3.8 3.8a2 2 0 0 1 .6 1.4V19a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2z"/><path d="M17 21v-7a1 1 0 0 0-1-1H8a1 1 0 0 0-1 1v7"/><path d="M7 3v4a1 1 0 0 0 1 1h7"/>',
  "trash": '<path d="M3 6h18"/><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6"/><path d="M8 6V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/><line x1="10" x2="10" y1="11" y2="17"/><line x1="14" x2="14" y1="11" y2="17"/>',
  "x": '<path d="M18 6 6 18"/><path d="m6 6 12 12"/>',
  "plus": '<path d="M5 12h14"/><path d="M12 5v14"/>',
  "maximize": '<polyline points="15 3 21 3 21 9"/><polyline points="9 21 3 21 3 15"/><line x1="21" x2="14" y1="3" y2="10"/><line x1="3" x2="10" y1="21" y2="14"/>',
  "radio": '<path d="M4.9 19.1C1 15.2 1 8.8 4.9 4.9"/><path d="M7.8 16.2c-2.3-2.3-2.3-6.1 0-8.5"/><circle cx="12" cy="12" r="2"/><path d="M16.2 7.8c2.3 2.3 2.3 6.1 0 8.5"/><path d="M19.1 4.9C23 8.8 23 15.2 19.1 19.1"/>',
  "panel-right": '<rect x="3" y="3" width="18" height="18" rx="2"/><path d="M15 3v18"/>',
  "file-plus": '<path d="M15 2H5a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2V7z"/><path d="M14 2v5h5"/><path d="M12 11v6"/><path d="M9 14h6"/>',
  "pen": '<path d="m12 19 7-7 3 3-7 7-3-3z"/><path d="m18 13-1.5-7.5L2 2l3.5 14.5L13 18l5-5z"/><path d="m2 2 7.586 7.586"/><circle cx="11" cy="11" r="2"/>',
  "candle": '<path d="M9 5v4"/><rect x="7" y="9" width="4" height="6" rx="1"/><path d="M9 15v2"/><path d="M17 3v2"/><rect x="15" y="5" width="4" height="8" rx="1"/><path d="M17 13v3"/><path d="M3 3v16a2 2 0 0 0 2 2h16"/>',
  "check": '<path d="M20 6 9 17l-5-5"/>',
  "chevron-down": '<path d="m6 9 6 6 6-6"/>',
  "chevron-up": '<path d="m18 15-6-6-6 6"/>',
  "chevron-left": '<path d="m15 18-6-6 6-6"/>',
  "code": '<polyline points="16 18 22 12 16 6"/><polyline points="8 6 2 12 8 18"/>',
  "zap": '<polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"/>',
  "arrowsUpDown": '<path d="m3 16 4 4 4-4"/><path d="M7 20V8"/><path d="m21 8-4-4-4 4"/><path d="M17 4v12"/>',
  "camera": '<path d="M14.5 4h-5L7 7H4a2 2 0 0 0-2 2v9a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2V9a2 2 0 0 0-2-2h-3l-2.5-3z"/><circle cx="12" cy="13" r="3"/>',
  "sun": '<circle cx="12" cy="12" r="4"/><path d="M12 2v2"/><path d="M12 20v2"/><path d="m4.93 4.93 1.41 1.41"/><path d="m17.66 17.66 1.41 1.41"/><path d="M2 12h2"/><path d="M20 12h2"/><path d="m6.34 17.66-1.41 1.41"/><path d="m19.07 4.93-1.41 1.41"/>',
  "moon": '<path d="M12 3a6 6 0 0 0 9 9 9 9 0 1 1-9-9Z"/>',
  "send": '<path d="m22 2-7 20-4-9-9-4Z"/><path d="M22 2 11 13"/>',
  "logout": '<path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4"/><polyline points="16 17 21 12 16 7"/><line x1="21" x2="9" y1="12" y2="12"/>',
  "chevron-right": '<path d="m9 18 6-6-6-6"/>',
  "gear": '<path d="M12.22 2h-.44a2 2 0 0 0-2 2v.18a2 2 0 0 1-1 1.73l-.43.25a2 2 0 0 1-2 0l-.15-.08a2 2 0 0 0-2.73.73l-.22.38a2 2 0 0 0 .73 2.73l.15.1a2 2 0 0 1 1 1.72v.51a2 2 0 0 1-1 1.74l-.15.09a2 2 0 0 0-.73 2.73l.22.38a2 2 0 0 0 2.73.73l.15-.08a2 2 0 0 1 2 0l.43.25a2 2 0 0 1 1 1.73V20a2 2 0 0 0 2 2h.44a2 2 0 0 0 2-2v-.18a2 2 0 0 1 1-1.73l.43-.25a2 2 0 0 1 2 0l.15.08a2 2 0 0 0 2.73-.73l.22-.39a2 2 0 0 0-.73-2.73l-.15-.08a2 2 0 0 1-1-1.74v-.5a2 2 0 0 1 1-1.74l.15-.09a2 2 0 0 0 .73-2.73l-.22-.38a2 2 0 0 0-2.73-.73l-.15.08a2 2 0 0 1-2 0l-.43-.25a2 2 0 0 1-1-1.73V4a2 2 0 0 0-2-2z"/><circle cx="12" cy="12" r="3"/>',
  "up": '<path d="M7 17 17 7M8 7h9v9"/>',
  "down": '<path d="M7 7l10 10M17 8v9H8"/>',
  "volume": '<polygon points="11 5 6 9 2 9 2 15 6 15 11 19 11 5"/><path d="M15.54 8.46a5 5 0 0 1 0 7.07"/>',
  "volumex": '<polygon points="11 5 6 9 2 9 2 15 6 15 11 19 11 5"/><line x1="22" x2="16" y1="9" y2="15"/><line x1="16" x2="22" y1="9" y2="15"/>',
  "grid": '<rect x="3" y="3" width="7" height="7" rx="1.5"/><rect x="14" y="3" width="7" height="7" rx="1.5"/><rect x="3" y="14" width="7" height="7" rx="1.5"/><rect x="14" y="14" width="7" height="7" rx="1.5"/>',
  "search": '<circle cx="11" cy="11" r="8"/><path d="m21 21-4.3-4.3"/>',
  "bell": '<path d="M6 8a6 6 0 0 1 12 0c0 7 3 9 3 9H3s3-2 3-9"/><path d="M10.3 21a1.94 1.94 0 0 0 3.4 0"/>',
  "wallet": '<path d="M19 7V4a1 1 0 0 0-1-1H5a2 2 0 0 0 0 4h15a1 1 0 0 1 1 1v4h-3a2 2 0 0 0 0 4h3a1 1 0 0 0 1-1v-2a1 1 0 0 0-1-1"/><path d="M3 5v14a2 2 0 0 0 2 2h15a1 1 0 0 0 1-1v-4"/>',
  "folder": '<path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"/>',
  "wrench": '<path d="M14.7 6.3a1 1 0 0 0 0 1.4l1.6 1.6a1 1 0 0 0 1.4 0l3.77-3.77a6 6 0 0 1-7.94 7.94l-6.91 6.91a2.12 2.12 0 0 1-3-3l6.91-6.91a6 6 0 0 1 7.94-7.94l-3.76 3.76z"/>'
};
function icon(name, size, cls) {
  return '<svg class="' + (cls || "") + '" width="' + (size || 14) + '" height="' + (size || 14) + '" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' + (ICONS[name] || "") + "</svg>";
}

/* ───────────── Built-in drawing tools: name + icon ───────────── */
const TOOL_NAMES = {
  cursor: "Cross cursor",
  trend: "Trend line",
  channel: "Parallel channel",
  hline: "Horizontal line",
  vline: "Vertical line",
  band: "Range / zone",
  rect: "Rectangle",
  arrow: "Arrow",
  fib: "Fibonacci retracement",
  brush: "Free brush",
  poly: "Polygon",
  text: "Text",
  ray: "Ray",
  eraser: "Eraser (delete a drawing)"
};
const TOOL_ICONS = {
  cursor: "mouse-pointer", trend: "slash", channel: "columns", hline: "minus",
  vline: "vline", band: "band", rect: "square", arrow: "arrow-up-right",
  fib: "percent", brush: "brush", poly: "hexagon", text: "type",
  ray: "move-up-right", eraser: "eraser"
};

/* ───────────── Candle data (seeded simulation + live feed) ───────────── */
const SYMBOLS = {
  BTCUSDT: { label: "BTC/USDT", base: 67240, vol: 0.011, decimals: 2 },
  ETHUSDT: { label: "ETH/USDT", base: 3268, vol: 0.013, decimals: 2 },
  SOLUSDT: { label: "SOL/USDT", base: 147.6, vol: 0.018, decimals: 2 },
  XAUUSD: { label: "XAU/USD", base: 2382, vol: 0.006, decimals: 2 }
};
/* Frames bar: owner orders 2026-11-18 removed 15s / 30s / 2m / 3m / 4H / 1D / 10s,
   then the 2026-11-23 order brought 10s / 15s / 30s / 4H back — the map mirrors
   the engine TFS list exactly (11 frames; 2m / 3m / 1D stay removed) */
const TIMEFRAMES = {
  "5s": 5 * 1000,
  "10s": 10 * 1000,
  "15s": 15 * 1000,
  "30s": 30 * 1000,
  "1m": 60 * 1000,
  "5m": 5 * 60000,
  "10m": 10 * 60000,
  "15m": 15 * 60000,
  "30m": 30 * 60000,
  "1H": 60 * 60000,
  "4H": 4 * 60 * 60000
};
function tfMs(k) { return TIMEFRAMES[k] || TIMEFRAMES["1m"]; }
const SYMBOL_KEYS = Object.keys(SYMBOLS);
const TF_KEYS = Object.keys(TIMEFRAMES);

function mulberry32(seed) {
  let a = seed >>> 0;
  return function () {
    a |= 0; a = (a + 0x6d2b79f5) | 0;
    let t = Math.imul(a ^ (a >>> 15), 1 | a);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}
function hashStr(s) {
  let h = 2166136261;
  for (let i = 0; i < s.length; i++) { h ^= s.charCodeAt(i); h = Math.imul(h, 16777619); }
  return h >>> 0;
}
function round(v, d) { const f = Math.pow(10, d); return Math.round(v * f) / f; }

function generateCandles(cfg, tfKey, count) {
  count = count || 620;
  tfKey = tfKey || "1m";
  const tfMs0 = tfMs(tfKey);
  const rnd = mulberry32(hashStr(cfg.label + ":" + tfKey));
  const tfSec = tfMs0 / 1000;
  const now = Math.floor(Date.now() / 1000);
  const endTime = Math.floor(now / tfSec) * tfSec;
  const candles = [];
  let price = cfg.base * (0.82 + rnd() * 0.36);
  let drift = 0, vola = cfg.vol, regimeLeft = 0;
  for (let k = 0; k < count; k++) {
    if (regimeLeft <= 0) {
      regimeLeft = 18 + Math.floor(rnd() * 60);
      const dir = rnd() < 0.42 ? 0 : rnd() < 0.5 ? 1 : -1;
      drift = dir * cfg.vol * (0.05 + rnd() * 0.22);
      vola = cfg.vol * (0.55 + rnd() * 1.15);
    }
    regimeLeft--;
    const open = price;
    const shock = (rnd() + rnd() + rnd() - 1.5) * 1.15;
    const close = Math.max(cfg.base * 0.05, open * (1 + drift + shock * vola));
    const wickUp = Math.abs(shock) * vola * (0.25 + rnd() * 0.9) * open;
    const wickDn = Math.abs(shock) * vola * (0.25 + rnd() * 0.9) * open;
    const high = Math.max(open, close) + wickUp * 0.6;
    const low = Math.min(open, close) - wickDn * 0.6;
    const bodyPct = Math.abs(close - open) / open;
    const volume = Math.round((0.6 + rnd() * 0.8 + bodyPct / Math.max(vola, 1e-9) * 0.35) * 9000);
    candles.push({
      time: endTime - (count - 1 - k) * tfSec,
      open: round(open, cfg.decimals),
      high: round(high, cfg.decimals),
      low: round(low, cfg.decimals),
      close: round(close, cfg.decimals),
      volume: volume
    });
    price = close;
  }
  return candles;
}
function stepCandle(c, vol) {
  const drift = (Math.random() - 0.5) * 2 * vol * 0.14 * c.close;
  const close = Math.max(1e-6, c.close + drift);
  return {
    time: c.time, open: c.open,
    close: close,
    high: Math.max(c.high, close),
    low: Math.min(c.low, close),
    volume: c.volume + Math.round(Math.random() * c.volume * 0.012 + 1)
  };
}
function newCandleFrom(prev, tfMs, vol) {
  const open = prev.close;
  const first = open * (1 + (Math.random() - 0.5) * 2 * vol * 0.1);
  return {
    time: prev.time + tfMs / 1000,
    open: open,
    high: Math.max(open, first),
    low: Math.min(open, first),
    close: first,
    volume: Math.round(50 + Math.random() * 300)
  };
}

/* ───────────── Code templates + ready examples (all disabled by default) ───────────── */
const INDICATOR_TEMPLATE = `// ═══════════════════════════════════════════════════════════
//  Chart Studio — Custom indicator
//  The code returns the indicator definition object via return { ... }
//
//  calculate(candles, s)  ← computation (runs on every data update)
//      candles : array of candles [{time, open, high, low, close, volume}]
//      s       : settings (from settings below, edited via the ⚙ icon on the chart)
//      returns : a number array, or an object like {mid, upper, lower} or {fast, slow}
//
//  render(ctx, values, h, s)  ← drawing (optional — without it every series is
//      drawn automatically as a line using the definition color / palette)
//      ctx    : Canvas 2D context
//      values : the calculate output
//      h      : coordinate helpers:
//          h.indexToX(i)   candle index → pixel X
//          h.priceToY(p)   price → pixel Y        (overlay type)
//          h.paneToY(v)    value → pixel Y        (pane type)
//          h.firstIdx / h.lastIdx / h.candles / h.THEME / h.barSpacing
//
//  Ready-made math helpers:
//      Indicators.sma(v, p)   Indicators.ema(v, p)
//      Indicators.bollinger(v, p, m)   Indicators.rsi(v, p)
//      Indicators.macd(v, f, sl, sg)   Indicators.volumeProfile(candles, bins)
//
//  Print messages: log('text') ← shows in the editor console
// ═══════════════════════════════════════════════════════════

return {
  label: 'My Custom Indicator',
  type: 'overlay',           // 'overlay' over the candles  |  'pane' in a bottom pane
  color: '#38bdf8',
  settings: { period: 20 },  // keys period/mult/fast/slow/signal/bins/color appear in the settings card

  calculate(candles, s) {
    const closes = candles.map(c => c.close);
    return Indicators.sma(closes, s.period);
  },

  // for the 'pane' type you can set the range (optional):
  // getRange(values, s) { return { min: 0, max: 100 }; },

  render(ctx, values, h, s) {
    if (!values) return;
    ctx.strokeStyle = s.color || this.color;
    ctx.lineWidth = 1.6;
    ctx.beginPath();
    let started = false;
    for (let i = h.firstIdx; i <= h.lastIdx; i++) {
      const v = values[i];
      if (v == null) { started = false; continue; }
      const x = h.indexToX(i);
      const y = this.type === 'pane' ? h.paneToY(v) : h.priceToY(v);
      if (!started) { ctx.moveTo(x, y); started = true; }
      else ctx.lineTo(x, y);
    }
    ctx.stroke();
  }
};
`;

const TOOL_TEMPLATE = `// ═══════════════════════════════════════════════════════════
//  Chart Studio — Custom drawing tool
//  The code returns the tool definition object via return { ... }
//
//  onStart(ctx)           when the drag starts
//      ctx = { x, y, idx, price }   ← pixel coordinates + (candle index, price)
//      return the drawing object where you store your data.
//
//  onUpdate(d, ctx)       while dragging — modify the drawing object d
//
//  onDraw(ctx, d, h)      drawing on every frame
//      h = { indexToX(i), priceToY(p), xToIndex(x), yToPrice(y),
//            chartLeft, chartRight, chartTop, chartBottom,
//            priceTop, priceBottom, barSpacing, THEME }
//
//  onHitTest(d, x, y, h)  return true if the click (x,y) is over the drawing
//                         (used for selection / deletion / properties panel)
//
//  Tip: store coordinates as (index, price) {i1, p1, i2, p2}
//         so your drawings stay glued to the candles when zooming/panning.
// ═══════════════════════════════════════════════════════════

return {
  label: 'My Custom Tool',
  icon: '✦',                 // the symbol shown in the tools bar
  defaultStyle: { color: '#38bdf8', lineWidth: 2 },

  onStart(ctx) {
    return { i1: ctx.idx, p1: ctx.price, i2: ctx.idx, p2: ctx.price };
  },

  onUpdate(d, ctx) {
    d.i2 = ctx.idx;
    d.p2 = ctx.price;
  },

  onDraw(ctx, d, h) {
    const x1 = h.indexToX(d.i1), y1 = h.priceToY(d.p1);
    const x2 = h.indexToX(d.i2), y2 = h.priceToY(d.p2);
    ctx.strokeStyle = d.color;
    ctx.lineWidth = d.lineWidth || 2;
    ctx.lineCap = 'round';
    ctx.beginPath();
    ctx.moveTo(x1, y1);
    ctx.lineTo(x2, y2);
    ctx.stroke();
    // handles at both ends
    ctx.fillStyle = d.color;
    for (const p of [[x1, y1], [x2, y2]]) {
      ctx.beginPath();
      ctx.arc(p[0], p[1], 3.5, 0, Math.PI * 2);
      ctx.fill();
    }
  },

  onHitTest(d, x, y, h) {
    const x1 = h.indexToX(d.i1), y1 = h.priceToY(d.p1);
    const x2 = h.indexToX(d.i2), y2 = h.priceToY(d.p2);
    const len = Math.hypot(x2 - x1, y2 - y1) || 1;
    const t = Math.max(0, Math.min(1, ((x - x1) * (x2 - x1) + (y - y1) * (y2 - y1)) / (len * len)));
    const px = x1 + t * (x2 - x1), py = y1 + t * (y2 - y1);
    return Math.hypot(x - px, y - py) <= 6;
  }
};
`;

const EXAMPLE_EMA_CROSS = `// Example 1 — EMA cross drawn over the candles
// Edit fast/slow from the ⚙ icon next to the indicator name on the chart
return {
  label: 'EMA Cross (example)',
  type: 'overlay',
  color: '#26a69a',
  settings: { fast: 9, slow: 21 },

  calculate(candles, s) {
    const closes = candles.map(c => c.close);
    return {
      fast: Indicators.ema(closes, s.fast),
      slow: Indicators.ema(closes, s.slow)
    };
  },

  render(ctx, v, h, s) {
    if (!v) return;
    const line = (arr, color, width) => {
      ctx.strokeStyle = color;
      ctx.lineWidth = width;
      ctx.beginPath();
      let started = false;
      for (let i = h.firstIdx; i <= h.lastIdx; i++) {
        const val = arr[i];
        if (val == null) { started = false; continue; }
        const x = h.indexToX(i), y = h.priceToY(val);
        if (!started) { ctx.moveTo(x, y); started = true; }
        else ctx.lineTo(x, y);
      }
      ctx.stroke();
    };
    line(v.slow, '#ef5350', 1.4);
    line(v.fast, '#26a69a', 1.6);
  }
};
`;

const EXAMPLE_RSI = `// Example 2 — RSI indicator in a bottom pane with 30/70 overbought/oversold zones
return {
  label: 'RSI (example)',
  type: 'pane',
  color: '#b39ddb',
  settings: { period: 14 },

  calculate(candles, s) {
    return Indicators.rsi(candles.map(c => c.close), s.period);
  },

  getRange() { return { min: 0, max: 100 }; },

  render(ctx, v, h, s) {
    if (!v) return;
    const y70 = h.paneToY(70), y30 = h.paneToY(30);
    // transparent 30-70 zone
    ctx.fillStyle = 'rgba(179,157,219,0.07)';
    ctx.fillRect(h.chartLeft, y70, h.chartRight - h.chartLeft, y30 - y70);
    // overbought/oversold levels
    ctx.setLineDash([3, 3]);
    for (const pair of [[y70, '#ef5350'], [y30, '#26a69a']]) {
      ctx.strokeStyle = pair[1];
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(h.chartLeft, pair[0]);
      ctx.lineTo(h.chartRight, pair[0]);
      ctx.stroke();
    }
    ctx.setLineDash([]);
    // indicator line
    ctx.strokeStyle = s.color || this.color;
    ctx.lineWidth = 1.6;
    ctx.beginPath();
    let started = false;
    for (let i = h.firstIdx; i <= h.lastIdx; i++) {
      const val = v[i];
      if (val == null) { started = false; continue; }
      const x = h.indexToX(i), y = h.paneToY(val);
      if (!started) { ctx.moveTo(x, y); started = true; }
      else ctx.lineTo(x, y);
    }
    ctx.stroke();
  }
};
`;

const EXAMPLE_SIGNAL_ARROW = `// Example 3 — "Signal Arrow" tool: click anywhere on the chart to place an arrow
return {
  label: 'Signal Arrow (example)',
  icon: '⬆',
  defaultStyle: { color: '#38bdf8', lineWidth: 2 },

  onStart(ctx) {
    return { i1: ctx.idx, p1: ctx.price };
  },

  onDraw(ctx, d, h) {
    const x = h.indexToX(d.i1);
    const y = h.priceToY(d.p1);
    ctx.strokeStyle = d.color;
    ctx.fillStyle = d.color;
    ctx.lineWidth = d.lineWidth || 2;
    ctx.lineCap = 'round';
    ctx.lineJoin = 'round';
    ctx.beginPath();
    ctx.moveTo(x, y + 16);
    ctx.lineTo(x, y - 13);
    ctx.moveTo(x - 7, y - 5);
    ctx.lineTo(x, y - 15);
    ctx.lineTo(x + 7, y - 5);
    ctx.stroke();
  },

  onHitTest(d, x, y, h) {
    const dx = x - h.indexToX(d.i1);
    const dy = y - h.priceToY(d.p1);
    return dx * dx + dy * dy < 22 * 22;
  }
};
`;

/* ───────────── Local storage + random names ───────────── */
const STORAGE_KEY = "badi-studio-v2";
const NAME_CHARS = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"; // no ambiguous O/0 or I/1

function randomSuffix(n) {
  n = n || 6;
  let s = "";
  const buf = new Uint32Array(n);
  if (window.crypto && crypto.getRandomValues) crypto.getRandomValues(buf);
  else for (let i = 0; i < n; i++) buf[i] = Math.floor(Math.random() * 0xffffffff);
  for (let i = 0; i < n; i++) s += NAME_CHARS[buf[i] % NAME_CHARS.length];
  return s;
}
/** Clean a user-typed file name (no illegal/path chars), spaces allowed */
function cleanName(s, fallback) {
  let t = String(s || "").trim().replace(/[\\/:*?"<>|]/g, "").replace(/\s+/g, " ").slice(0, 40).trim();
  return t || fallback;
}
/** Append " 2", " 3" … when the name already exists */
function uniqueFileName(base) {
  const taken = {};
  files.forEach((f) => { taken[f.fileName] = 1; });
  if (!taken[base]) return base;
  const m = base.match(/(\.[a-z]+)$/i);
  const ext = m ? m[1] : "";
  const stem = m ? base.slice(0, base.length - ext.length) : base;
  let n = 2;
  while (taken[stem + " " + n + ext]) n++;
  return stem + " " + n + ext;
}
/** Display name for chart legend/alerts — file name without the extension */
function fileLabel(s) { return String(s || "").replace(/\.(js|py)$/i, ""); }

/** Build a new file — the user chooses the name and the language (js / py) */
function makeFile(kind, userName) {
  const sfx = randomSuffix(6);
  const isPy = kind === "py";
  const fallback = isPy ? "Python Indicator" : (kind === "tool" ? "My Tool" : "My Indicator");
  const code = isPy
    ? ((window.__BADI_BOOT_FILES && window.__BADI_BOOT_FILES.pyTemplate) || "# Python indicator\n")
    : (kind === "tool" ? TOOL_TEMPLATE : INDICATOR_TEMPLATE);
  return {
    id: (isPy ? "py_" : kind === "tool" ? "tool_" : "ind_") + sfx.toLowerCase(),
    fileName: uniqueFileName(cleanName(userName, fallback) + (isPy ? ".py" : ".js")),
    kind: isPy ? "py" : kind,
    code: code,
    enabled: false,
    createdAt: Date.now()
  };
}
function loadFiles() {
  try {
    const raw = localStorage.getItem(STORAGE_KEY);
    if (!raw) return null;
    const data = JSON.parse(raw);
    if (!data || !Array.isArray(data.files)) return null;
    return data.files.filter((f) => f && typeof f.id === "string" && typeof f.code === "string" && (f.kind === "indicator" || f.kind === "tool"));
  } catch (e) { return null; }
}
function saveFiles(list) {
  try { localStorage.setItem(STORAGE_KEY, JSON.stringify({ files: list })); } catch (e) { /* storage full or blocked */ }
}
function seedExamples() {
  const s1 = randomSuffix(6), s2 = randomSuffix(6), s3 = randomSuffix(6);
  return [
    { id: "ind_" + s1.toLowerCase(), fileName: "EMA Cross.js", kind: "indicator", code: EXAMPLE_EMA_CROSS, enabled: false, createdAt: Date.now() },
    { id: "ind_" + s2.toLowerCase(), fileName: "RSI Zones.js", kind: "indicator", code: EXAMPLE_RSI, enabled: false, createdAt: Date.now() - 1000 },
    { id: "tool_" + s3.toLowerCase(), fileName: "Signal Arrow.js", kind: "tool", code: EXAMPLE_SIGNAL_ARROW, enabled: false, createdAt: Date.now() - 2000 }
  ];
}

/* ── BSE Layer 1 — the JS sandbox: user code runs in a CLOSED scope ──
   Every escape hatch that could reach the network, the page, the storage or the engine
   itself is shadowed with undefined as a function parameter, so a free reference inside
   user code resolves to nothing instead of the real global. Scripts keep the standard
   language globals (Math, JSON, Date, Array, Object, RegExp, …) and the injected API
   (Indicators / THEME / log) — everything else is unreachable.
   In-page JavaScript can never be perfectly isolated on its own (constructor chains stay
   theoretical) — that is exactly why Layers 2–4 exist on top: the Content-Security-Policy
   in the page head pins the page network to the chart/editor CDN only (the engine itself
   rejects any other connection), the console bridge is flood/size-guarded, every request
   is re-validated in the backend, and the bot token never enters this page at all. */
const _SHADOW = ["fetch", "XMLHttpRequest", "WebSocket", "EventSource", "Worker",
  "SharedWorker", "ServiceWorker", "importScripts", "navigator", "localStorage",
  "sessionStorage", "indexedDB", "caches", "document", "window", "globalThis",
  "self", "parent", "top", "frames", "opener", "postMessage", "location", "history",
  "alert", "confirm", "prompt", "print", "open", "close", "Notification", "Image",
  "Audio", "AudioContext", "Function", "Reflect", "Proxy", "WebAssembly",
  "Request", "Response", "Headers", "URL", "URLSearchParams", "Blob", "File",
  "FileReader", "FormData", "AbortController", "addEventListener",
  "removeEventListener", "dispatchEvent"];
  /* NOTE: "eval" is deliberately NOT shadowed — strict mode forbids binding it. A DIRECT
     eval inside the sandbox still resolves in the sandbox scope chain, so every shadowed
     name stays undefined there; and the CSP network layer holds regardless of any escape. */

/** Run user code in a closed scope and return the definition object (must end with return {...}) */
function compileScript(code, logFn) {
  try {
    const fn = new Function("Indicators", "THEME", "log", _SHADOW.join(","),
                            '"use strict";\n' + code);
    const args = [window.Indicators, window.THEME, logFn];
    for (let i = 0; i < _SHADOW.length; i++) args.push(undefined);
    const def = fn.apply(null, args);
    if (!def || typeof def !== "object") {
      return { def: null, error: "The code must return the definition object via return { ... }" };
    }
    return { def: def, error: null };
  } catch (e) {
    return { def: null, error: e instanceof Error ? e.message : String(e) };
  }
}

/* ───────────── State ───────────── */
let files = [];
let activeId = null;
const dirtyIds = new Set();   // files not saved yet (● dot)
const editedIds = new Set();  // code edited after the last successful run (↻ re-run)
let editorOpen = false;
let editorW = 430;
let tool = "cursor";
let symbol = "BTCUSDT";       // web-mode default asset key
let live = true;               /* Live candles always animate directly — no play/pause button (user request) */
let msgs = [];
let msgSeq = 0;
/* v3.0.56 (owner request: «نريده ان يكون خفيف في الاستخدام دون ما يحدث لاج»):
   السجل كان يعيد بناء innerHTML الكامل (81 رسالة + esc لكل سطر + scrollTop قسري
   يعيد الحساب) مع كل سطر log() — موجة جلب/إعادة اتصال تغرق الصفحة وتجمّدها.
   الآن السجل يجمع الطلبات: رسم واحد كل 120ms على الأكثر، والسجل المطوي
   لا يرسم إطلاقًا حتى التوسيع (consoleDirty). النتيجة نفسها: نفس الشكل،
   نفس القائمة المقيدة 81، نفس التمرير التلقائي — بلا فيضان. */
let consoleDirty = false;
const errCounts = new Map();
let saveTimer = 0;
let saveBtnBackT = 0;          /* v3.0.48: مؤقت رجوع زر الحفظ من علامة الصح لأيقونته */

/* ── Multi-chart state: each chart runs on its own with its currency name and timeframe ── */
let panes = [];               // {el, head, cv, chart, dataArr, asset, tf, tick}
/* General UI state: bottom status bar + countdown next to the live candle —
   managed from the desktop settings panel and persisted in localStorage (user request) */
window.__BADI_UI__ = (function () {
  var sb = true, cd = true;
  try { sb = localStorage.getItem("badiStatusBar") !== "0"; } catch (e) {}
  try { cd = localStorage.getItem("badiCd") !== "0"; } catch (e) {}
  return { sb: sb, cd: cd };
})();
try { var _badiSb = document.getElementById("statusBar"); if (_badiSb) _badiSb.style.display = window.__BADI_UI__.sb ? "" : "none"; } catch (e) {}

let activePane = 0;           // the selected pane (light border + editor target)
let primaryPane = 0;          // the pane fed by the desktop engine (asset === CUR_ASSET)
let CUR_ASSET = "";           // active currency label (embedded: synced from Python)
const activeFile = () => files.find((f) => f.id === activeId) || null;
const aPane = () => panes[activePane] || null;
const aChart = () => (panes[activePane] ? panes[activePane].chart : null);
const pChart = () => (panes[primaryPane] ? panes[primaryPane].chart : null);
/* ── v3.0.51 (أمر المالك: «جنب زر بوت تلجرام ضف زر اختيار اي نوع شموع»): نوع
   الشموع — كل الأنواع التي تدعمها مكتبة chart-webgl.js v2.38.2. الاختيار
   يُطبَّق على كل اللوحات المفتوحة (ctApply)، واللوحات الجديدة ترثه، ويُحفظ في
   localStorage مثل بقية إعدادات الواجهة (badiStatusBar/badiCd) ── */
const CT_LIST = [
  { id: "candles",        en: "Candles",        ar: "شموع",          ic: "candle" },
  { id: "heikin_ashi",    en: "Heikin Ashi",    ar: "هايكن آشي",     ic: "candle" },
  { id: "hollow_candles", en: "Hollow Candles", ar: "شموع مجوّفة",    ic: "candle" },
  { id: "bars",           en: "Bars (OHLC)",    ar: "أعمدة OHLC",     ic: "arrowsUpDown" },
  { id: "hlc_bars",       en: "HLC Bars",       ar: "أعمدة HLC",      ic: "arrowsUpDown" },
  { id: "high_low",       en: "High-Low",       ar: "قمة-قاع",       ic: "arrowsUpDown" },
  { id: "line",           en: "Line",           ar: "خط",            ic: "move-up-right" },
  { id: "line_markers",   en: "Line + Markers", ar: "خط بعلامات",     ic: "arrow-up-right" },
  { id: "step_line",      en: "Step Line",      ar: "خط متدرّج",      ic: "move-up-right" },
  { id: "area",           en: "Area",           ar: "مساحة",         ic: "band" },
  { id: "hlc_area",       en: "HLC Area",       ar: "مساحة HLC",      ic: "band" },
  { id: "baseline",       en: "Baseline",       ar: "خط الأساس",      ic: "minus" },
  { id: "columns",        en: "Columns",        ar: "أعمدة",         ic: "columns" },
  { id: "range_bars",     en: "Range Bars",     ar: "أعمدة المدى",    ic: "square" },
  { id: "volume_candles", en: "Volume Candles", ar: "شموع الحجم",     ic: "volume" },
  { id: "footprint",      en: "Footprint",      ar: "بصمة الأوامر",   ic: "grid" }
];
let CT_TYPE = "candles";
try {
  var _ctSaved = localStorage.getItem("badiChartType");
  if (_ctSaved && CT_LIST.some(function (t) { return t.id === _ctSaved; })) CT_TYPE = _ctSaved;
} catch (e) {}
function ctApply(id) {
  if (!CT_LIST.some(function (t) { return t.id === id; })) return;
  CT_TYPE = id;
  try { localStorage.setItem("badiChartType", id); } catch (e) {}
  panes.forEach(function (p) {
    try { if (p.chart && typeof p.chart.setChartType === "function") p.chart.setChartType(id); } catch (e) {}
  });
}
function paneIdxByAsset(name) { return panes.findIndex((p) => p.asset === name); }
/** Symbol simulation config for any board name (known labels reuse SYMBOLS) */
function assetCfg(name) {
  for (const k of SYMBOL_KEYS) if (SYMBOLS[k].label === name) return SYMBOLS[k];
  const h = hashStr(name);
  if (name.indexOf("BTC") >= 0) return { label: name, base: 67000 + (h % 400), vol: 0.011, decimals: 2 };
  if (name.indexOf("ETH") >= 0) return { label: name, base: 3260 + (h % 60), vol: 0.013, decimals: 2 };
  if (name.indexOf("XAU") >= 0) return { label: name, base: 2380 + (h % 20), vol: 0.006, decimals: 2 };
  return { label: name, base: 0.6 + (h % 1800) / 1000, vol: 0.0011, decimals: name.indexOf("JPY") >= 0 ? 3 : 5 };
}

/* ───────────── Console ───────────── */
function log(kind, text) {
  msgSeq++;
  msgs.push({ id: msgSeq, at: Date.now(), kind: kind, text: text });
  if (msgs.length > 81) msgs = msgs.slice(-81);
  /* v3.0.56: رسم مجمع — موجة سطور تصل معًا ترسم مرة واحدة كل 120ms بدل
     innerHTML كامل لكل سطر. renderConsole المباشر (الإقلاع/المسح) كما هو. */
  if (!log.__t) {
    log.__t = setTimeout(function () { log.__t = 0; renderConsole(); }, 120);
  }
}
function renderConsole() {
  const box = $("consoleMsgs");
  /* v3.0.56: السجل المطوي مخفي — لا يرسم حتى التوسيع (applyConH ينشر
     window.__badiConMin ويستدعي renderConsole عند التوسيع لما تراكم) */
  if (window.__badiConMin) { consoleDirty = true; return; }
  consoleDirty = false;
  box.innerHTML = msgs.length === 0
    ? '<p class="cempty">Run messages, errors and log() output appear here…</p>'
    : msgs.map((m) => '<div class="msg ' + m.kind + '"><span class="t">' + new Date(m.at).toLocaleTimeString("en-GB") + '</span><span class="x">' + esc(m.text) + "</span></div>").join("");
  box.scrollTop = box.scrollHeight;
}

/* ───────────── Render: file tabs ───────────── */
function renderTabs() {
  const box = $("tabsRow");
  const ar = window.__BADI_LANG__ === "ar";
  let h = files.map((f) => {
    const on = f.id === activeId;
    const isBadi = f.kind === "badi";
    const kIcon = isBadi ? "lock" : (f.kind === "indicator" ? "candle" : "pen");
    const kCls = isBadi ? "t-badi" : (f.kind === "indicator" ? "t-ind" : "t-tool");
    const dotTitle = isBadi ? (ar ? "مؤشر مشفر (BADI)" : "Encrypted indicator (BADI)")
                            : (f.enabled ? "Applied to the chart" : "Stopped");
    const t = isBadi ? (ar ? esc(f.fileName) + " — مؤشر مشفر: انقر لفك التشفير وفتحه" : esc(f.fileName) + " — encrypted indicator: click to decrypt and open") : esc(f.fileName);
    return '<div class="tab' + (on ? " on" : "") + (isBadi ? " badi" : "") + '" data-id="' + f.id + '" title="' + t + '">'
      + (isBadi ? "" : '<span class="dot' + (f.enabled ? " on" : "") + '" title="' + dotTitle + '"></span>')
      + '<span class="kind ' + kCls + '">' + icon(kIcon, 11) + "</span>"
      + '<span dir="ltr" class="mono">' + esc(f.fileName) + "</span>"
      + (dirtyIds.has(f.id) ? '<span class="dirty" title="Unsaved">●</span>' : "")
      + '<button class="tab-x" data-x="' + f.id + '" title="Delete file" aria-label="Delete ' + esc(f.fileName) + '">' + icon("x", 11) + "</button>"
      + "</div>";
  }).join("");
  h += '<button class="tab-add" id="tabAdd" title="New file" aria-label="New file">' + icon("plus", 13) + "</button>";
  h += '<button class="tab-add ed-close" data-edclose="1" title="Close editor" aria-label="Close editor">' + icon("x", 13) + "</button>";
  box.innerHTML = h;
}

/* ───────────── Render: run button states ─────────────
   ▶ stopped (sky) / ■ running on the chart (green) / ↻ edited after run */
function renderRunBtn() {
  const f = activeFile();
  if (!f) return;
  const btn = $("runBtn");
  const edited = editedIds.has(f.id);
  if (!f.enabled) {
    btn.className = "abtn";
    btn.innerHTML = icon("play", 13);
    btn.title = "Run and apply to the chart (Ctrl+Enter)";
    btn.setAttribute("aria-label", "Run");
  } else if (edited) {
    btn.className = "rbtn";
    btn.innerHTML = icon("rotate", 13);
    btn.title = "Code changed since the last run — click to re-run with the new code (Ctrl+Enter)";
    btn.setAttribute("aria-label", "Re-run");
  } else {
    btn.className = "rbtn";
    btn.innerHTML = icon("stop", 10);
    btn.title = "Running on the chart now — click to stop";
    btn.setAttribute("aria-label", "Stop");
  }
}

/* ───────────── Render: editor toolbar ───────────── */
function renderEdBar() {
  const f = activeFile();
  $("edBarFull").hidden = !f;
  $("edBarEmpty").hidden = !!f;
  if (!f) return;
  renderRunBtn();
  paintSaveBtnIdle();   /* v3.0.48: أيقونة الحفظ + إزالة حالة صح لو كانت عالقة */
  const kc = $("kindChip");
  kc.className = "kindchip " + (f.kind === "indicator" ? "ind" : "tool");
  kc.innerHTML = icon(f.kind === "indicator" ? "candle" : "pen", 13);
  kc.title = f.kind === "indicator" ? "Indicator" : "Drawing tool";
  $("edFileName").textContent = f.fileName;
  /* v3.0.39 (owner request): زر «إضافة إلى أدواتي» يظهر فقط عندما يكون الملف المفتوح
     أداة رسم — اختيار «أداة رسم» بدل «مؤشر» في معالج الإنشاء هو ما يُظهره، والمؤشر
     لا يظهر له الزر أبدًا، ولا تُدرج أي أداة في القائمة إلا بهذا الزر حرفيًا. */
  const etl = $("edToolList");
  if (etl) {
    const isTool = f.kind === "tool";
    etl.hidden = !isTool;
    if (isTool) {
      const arE = window.__BADI_LANG__ === "ar";
      const inList = isToolInMyTools(f.id);
      etl.className = "ibtn wide" + (inList ? " on" : "");
      etl.innerHTML = inList ? icon("check", 13) + '<span class="btxt">In my tools</span>'
                             : icon("plus", 13) + '<span class="btxt">Add to my tools</span>';
      etl.title = inList ? (arE ? "مضافة إلى قائمة أدواتي — انقر للإزالة من القائمة (الملف يبقى في المحرر)"
                                : "Added to MY TOOLS — click to remove it from the list (the file stays in the editor)")
                         : (arE ? "إضافة هذه الأداة إلى قائمة أدواتي (زر أدواتي جنب بوت تلجرام)"
                                : "Add this tool to MY TOOLS (the My Tools button next to the Telegram bot)");
      etl.setAttribute("aria-label", inList ? "Remove this tool from my tools list" : "Add this tool to my tools list");
    }
  }
}

/* ───────────── Render: code area ───────────── */
function renderCodeArea() {
  const f = activeFile();
  $("codeEmpty").classList.toggle("show", !f);
  $("codeHost").hidden = !f;
  if (!f) return;
  editorSetCode(f.code, f.id);
}

/* ───────────── Render: timeframe, editor toggle ───────────── */
let tfCollapsed = false;
function applyTfCollapse() {
  /* Frames arrow (user request): when collapsed, all buttons hide and only the selected frame
     stays visible so the user knows where the frames live */
  const tg = $("tfGroup");
  if (!tg) return;
  const act = aPane() ? aPane().tf : "";
  tg.querySelectorAll(".tf").forEach((b) => b.classList.toggle("tf-hidden", tfCollapsed && b.dataset.tf !== act));
  const ar = $("tfArrow");
  if (ar) ar.classList.toggle("on", tfCollapsed);
}
function renderTf() {
  document.querySelectorAll(".tf").forEach((b) => b.classList.toggle("on", b.dataset.tf === (aPane() ? aPane().tf : "")));
  applyTfCollapse();
}
function renderEdToggle() {
  $("edToggle").className = "ibtn wide" + (editorOpen ? " on" : "");
  $("edToggle").title = editorOpen ? "Close editor" : "Open editor";
  $("editorPane").hidden = !editorOpen;
  /* v3.0.15: نفس كسر 720px الجديد — المقبض يظهر في وضع سطح المكتب فقط */
  $("resizeHandle").hidden = !editorOpen || window.innerWidth < 720;
  if (editorOpen) ensureMonaco();
}
function applyEdW() {
  /* v3.0.15 (تقرير المالك: تشوه الشارت عند التصغير): كسر 720px بدل 1024px،
     وسقف عرض المحرر 55% من النافذة — حتى لا يخنق المحرر ذو العرض الثابت
     الشارت في النوافذ الصغيرة ويجبر الشموع على الانضغاط */
  if (window.innerWidth >= 720) {
    const cap = Math.max(240, Math.floor(window.innerWidth * 0.55));
    $("editorPane").style.width = Math.min(editorW, cap) + "px";
  }
  else $("editorPane").style.width = "";
}

/* ═══════════ Chart Colors management (user request) ═══════════
   The user can change candle colors (bull/bear), volume colors, background,
   grid, axis text, crosshair, drawing color, AND each indicator color.
   Colors are saved in localStorage and restored on boot. They are applied
   on top of the app theme through Indicators.colors(). */

const CHART_COLORS_KEY = "badiChartColors";
let chartColors = {};

function loadChartColors() {
  try {
    const raw = localStorage.getItem(CHART_COLORS_KEY);
    if (raw) chartColors = JSON.parse(raw) || {};
  } catch (e) { chartColors = {}; }
}

function saveChartColors() {
  try { localStorage.setItem(CHART_COLORS_KEY, JSON.stringify(chartColors)); } catch (e) {}
}

function applyChartColors() {
  /* Layered over the app theme: rebuilt from the pure theme every time, so the
     user colors survive dark/light switches and never contaminate the base.
     Includes axisBorder (the chart borders) — beyond the Indicators.colors()
     script whitelist, applied directly through setTheme on every pane. */
  try {
    var user = {};
    ["bg", "bull", "bear", "bullVol", "bearVol", "grid", "axisText", "crosshair", "drawing", "axisBorder"]
      .forEach(function (k) {
        if (typeof chartColors[k] === "string" && chartColors[k]) user[k] = chartColors[k];
      });
    window.__BADI_CHART_USER__ = user;
    var base = (window.__badiThemeKit && window.__badiThemeKit.chartTheme(window.__BADI_APP_THEME__)) ||
               window.__BADI_CHART_THEME__ || {};
    var merged = Object.assign({}, base, user);
    /* CRITICAL (user report: the new settings did not change the candle colors):
       the merged map must REPLACE __BADI_CHART_THEME__ itself — a new pane is born
       from that map, so without this the fresh pane silently lost every user color. */
    window.__BADI_CHART_THEME__ = merged;
    panes.forEach(function (p) {
      try {
        if (p.chart && typeof p.chart.setTheme === "function") p.chart.setTheme(merged);
        if (p.chart && typeof p.chart.invalidate === "function") p.chart.invalidate();
      } catch (e) {}
    });
    try { if (window.__badiRefitIndicatorLabels) window.__badiRefitIndicatorLabels(); } catch (e) {}
    /* Re-apply ladder: defeats any render throttle / mid-frame race so the candles
       are seen in the new color on the very next frames, no matter what. */
    ["__badiCcT1", "__badiCcT2"].forEach(function (tk, i) {
      try { clearTimeout(window[tk]); } catch (e) {}
      window[tk] = setTimeout(function () {
        try {
          panes.forEach(function (p) {
            try { if (p.chart && typeof p.chart.setTheme === "function") p.chart.setTheme(merged); } catch (e) {}
          });
        } catch (e) {}
      }, i === 0 ? 120 : 400);
    });
  } catch (e) {}
  /* v3.0.58 (owner: «ذيل الشمعة بلون مختلف… وايطارها بلون مختلف») — the candle
     WICK and candle BORDER are not theme keys: the wick goes through the
     library's own viewSettings.wickColor on every pane (null = follow candle
     colors — the same model the library's settings card uses), the border rides
     window.__BADI_CANDLE_COLORS__ and is drawn by the page-side GL instanced
     patch. Body colors stay theme.bull/bear through setTheme above.
     v3.0.66 (owner: «ضف في الاعدادات بطاقة… لون الشموع باكثر… الايطار بلون
     والذيل بلون والجسم بلون») — PER-DIRECTION colors: wickUp / wickDown /
     borderUp / borderDown join chartColors and __BADI_CANDLE_COLORS__. The
     WebGL patch paints each candle with ITS direction color, else the single
     wick/border value (the ⚙ on-chart card keeps working), else the library
     default. The library's own wick key stays ONE color, so viewSettings takes
     the single wick, else the shared value when wickUp === wickDown, else null
     (the no-GPU Canvas2D fallback then follows the candle body — its
     documented behavior; WebGL is the normal path). */
  try {
    var _cfx = function (k) { return (typeof chartColors[k] === "string" && chartColors[k]) ? chartColors[k] : null; };
    var _wick = _cfx("wick");
    var _bord = _cfx("candleBorder");
    var _wickU = _cfx("wickUp"), _wickD = _cfx("wickDown");
    var _bordU = _cfx("borderUp"), _bordD = _cfx("borderDown");
    window.__BADI_CANDLE_COLORS__ = { wick: _wick, border: _bord,
                                      wickUp: _wickU, wickDown: _wickD,
                                      borderUp: _bordU, borderDown: _bordD };
    var _vwick = _wick || ((_wickU && _wickD && _wickU === _wickD) ? _wickU : null);
    panes.forEach(function (p) {
      try {
        if (p.chart && p.chart.viewSettings) p.chart.viewSettings.wickColor = _vwick;
        if (p.chart && typeof p.chart.setViewSettings === "function") p.chart.setViewSettings({ wickColor: _vwick });
      } catch (e) {}
    });
  } catch (e) {}
  applyIndicatorColors();
}

function applyIndicatorColors() {
  try {
    var saved = chartColors.__indicators || {};
    panes.forEach(function (p) {
      var ch = p && p.chart;
      if (!ch || !ch.indicatorStates || !ch.indicatorStates.forEach) return;
      ch.indicatorStates.forEach(function (st, id) {
        if (!st || !st.def) return;
        if (saved[id]) {
          st.def.color = saved[id];
          st.def.__badiOrigColor = saved[id];
          st.def.__badiUserColor = saved[id];
        }
      });
      try { if (typeof ch.invalidate === "function") ch.invalidate(); } catch (e) {}
    });
  } catch (e) {}
}

function getIndicatorColor(id) {
  try {
    for (var i = 0; i < panes.length; i++) {
      var ch = panes[i] && panes[i].chart;
      if (!ch || !ch.indicatorStates) continue;
      var st = ch.indicatorStates.get ? ch.indicatorStates.get(id) : null;
      if (st && st.def) {
        return st.def.__badiUserColor || st.def.__badiOrigColor || st.def.color || "#38bdf8";
      }
    }
  } catch (e) {}
  return "#38bdf8";
}

function setIndicatorColor(id, color) {
  try {
    if (!chartColors.__indicators) chartColors.__indicators = {};
    chartColors.__indicators[id] = color;
    saveChartColors();
    panes.forEach(function (p) {
      var ch = p && p.chart;
      if (!ch || !ch.indicatorStates) return;
      var st = ch.indicatorStates.get ? ch.indicatorStates.get(id) : null;
      if (st && st.def) {
        st.def.color = color;
        st.def.__badiOrigColor = color;
        st.def.__badiUserColor = color;
      }
      try { if (typeof ch.invalidate === "function") ch.invalidate(); } catch (e) {}
    });
  } catch (e) {}
}

function resetIndicatorColor(id) {
  try {
    if (chartColors.__indicators) delete chartColors.__indicators[id];
    saveChartColors();
    panes.forEach(function (p) {
      var ch = p && p.chart;
      if (!ch || !ch.indicatorStates) return;
      var st = ch.indicatorStates.get ? ch.indicatorStates.get(id) : null;
      if (st && st.def) {
        var orig = st.def.__badiOrigColor || st.def.color || "#38bdf8";
        st.def.color = orig;
        st.def.__badiUserColor = undefined;
      }
      try { if (typeof ch.invalidate === "function") ch.invalidate(); } catch (e) {}
    });
    if (window.__badiRefitIndicatorLabels) window.__badiRefitIndicatorLabels();
  } catch (e) {}
}

function resetOneChartColor(key) {
  if (chartColors[key]) {
    delete chartColors[key];
    saveChartColors();
  }
  applyChartColors();
}

function resetAllChartColors() {
  chartColors = {};
  saveChartColors();
  applyChartColors();   /* user map empty → the pure app theme colors again */
  try {
    panes.forEach(function (p) {
      var ch = p && p.chart;
      if (!ch || !ch.indicatorStates) return;
      ch.indicatorStates.forEach(function (st, id) {
        if (st && st.def) { st.def.__badiUserColor = undefined; }
      });
    });
    if (window.__badiRefitIndicatorLabels) window.__badiRefitIndicatorLabels();
  } catch (e) {}
}

function isValidHex(s) { return /^#[0-9a-fA-F]{6}$/.test(s); }


function renderAll() {
  renderTabs(); renderEdBar(); renderCodeArea(); renderTf(); renderConsole();
}
/* ═══════════ File operations: run / stop / delete / create ═══════════ */

/* ═══ Indicator label readability (owner report) ═══
   The chart library paints each indicator name (and its dot) with the indicator's own
   color — a black label vanishes on the dark theme and a white label vanishes on the
   light theme. We never touch the author's color for the drawing itself; instead the
   LABEL color is re-fitted to the active theme: if it cannot be read on the pane
   background it is mixed toward white (dark theme) or toward near-black (light theme)
   until the contrast is safe, and the original color is kept aside so a theme switch
   recomputes from the author's value, never from a previously fitted one. */
function __badiParseColor(c) {
  if (typeof c !== "string") return null;
  const s = c.trim();
  let m = /^#([0-9a-fA-F]{3,8})$/.exec(s);
  if (m) {
    let h = m[1];
    if (h.length === 3 || h.length === 4) h = h.split("").map((x) => x + x).join("");
    if (h.length < 6) return null;
    return { r: parseInt(h.slice(0, 2), 16), g: parseInt(h.slice(2, 4), 16), b: parseInt(h.slice(4, 6), 16) };
  }
  m = /^rgba?\(([^)]+)\)$/i.exec(s);
  if (m) {
    const p = m[1].split(",").map((x) => parseFloat(x));
    if (p.length >= 3 && p.slice(0, 3).every((n) => isFinite(n))) return { r: p[0], g: p[1], b: p[2] };
  }
  return null;
}
function __badiRelLum(c) {
  const f = (u) => { u /= 255; return u <= 0.03928 ? u / 12.92 : Math.pow((u + 0.055) / 1.055, 2.4); };
  return 0.2126 * f(c.r) + 0.7152 * f(c.g) + 0.0722 * f(c.b);
}
function __badiContrast(a, b) {
  const l1 = Math.max(__badiRelLum(a), __badiRelLum(b));
  const l2 = Math.min(__badiRelLum(a), __badiRelLum(b));
  return (l1 + 0.05) / (l2 + 0.05);
}
function __badiLabelColor(orig, dark, bgCss) {
  const bg = __badiParseColor(bgCss) || (dark ? { r: 14, g: 16, b: 21 } : { r: 255, g: 255, b: 255 });
  const c = __badiParseColor(orig);
  if (!c) return dark ? "#dbe4f0" : "#1f2733";   /* no color given → a safe readable default */
  if (__badiContrast(c, bg) >= 3.0) return null; /* already readable → keep the author's color */
  const to = dark ? { r: 255, g: 255, b: 255 } : { r: 16, g: 24, b: 39 };
  let out = c;
  for (let i = 0; i < 40 && __badiContrast(out, bg) < 3.0; i++) {
    out = { r: Math.round(out.r + (to.r - out.r) * 0.1),
            g: Math.round(out.g + (to.g - out.g) * 0.1),
            b: Math.round(out.b + (to.b - out.b) * 0.1) };
  }
  return "#" + [out.r, out.g, out.b].map((x) => ("0" + Math.max(0, Math.min(255, x)).toString(16)).slice(-2)).join("");
}
/* Re-fit every indicator label color on every open pane to the active theme. Runs after
   each indicator lands on a chart (through the addIndicator wrapper in setupChart) and on
   every app/chart theme change. Idempotent: each def carries its original color aside. */
window.__badiRefitIndicatorLabels = function () {
  try {
    if (typeof panes === "undefined" || !panes || !panes.forEach) return;
    const t = window.__BADI_APP_THEME__;
    let dark = t ? !!t.dark : true;
    let bgCss = (t && t.c && (t.c.card || t.c.bg)) || "";
    if (!bgCss) { try { bgCss = getComputedStyle(document.body).backgroundColor; } catch (e) { bgCss = ""; } }
    if (!bgCss || bgCss === "transparent" || bgCss === "rgba(0, 0, 0, 0)") bgCss = dark ? "#0e1015" : "#ffffff";
    else if (!t) { const bc = __badiParseColor(bgCss); if (bc) dark = __badiRelLum(bc) < 0.5; }
    const key = (dark ? "D:" : "L:") + bgCss;
    panes.forEach((p) => {
      const ch = p && p.chart;
      if (!ch || !ch.indicatorStates || !ch.indicatorStates.forEach) return;
      ch.indicatorStates.forEach((st) => {
        const d = st && st.def;
        if (!d) return;
        if (d.__badiOrigColor === undefined) d.__badiOrigColor = d.color;
        const fitted = __badiLabelColor(d.__badiOrigColor, dark, bgCss);
        if (fitted !== null) d.color = fitted;
        d.__badiLabelKey = key;
      });
      try { if (typeof ch.invalidate === "function") ch.invalidate(); } catch (e) {}
    });
  } catch (e) {}
};

/** Wrap user hooks with error capture (same error shown at most twice) */
function guardDef(f, def) {
  const out = Object.assign({}, def, { id: f.id, label: fileLabel(f.fileName) || def.label });
  const hooks = ["calculate", "render", "getRange", "onStart", "onUpdate", "onDraw", "onHitTest"];
  for (const h of hooks) {
    const fn = def[h];
    if (typeof fn !== "function") continue;
    out[h] = function (...args) {
      try {
        return fn.apply(def, args);
      } catch (e) {
        const n = (errCounts.get(f.id + h) || 0) + 1;
        errCounts.set(f.id + h, n);
        if (n <= 2) log("err", f.fileName + " · " + h + "(): " + (e instanceof Error ? e.message : String(e)));
        else if (n === 3) log("info", "Stopped showing errors for " + f.fileName + " · " + h + "() (issue persists)");
        throw e;
      }
    };
  }
  return out;
}

/** Default line renderer — used when an indicator defines calculate() but no render().
 *  Draws every series as a line: arrays directly, objects key-by-key with a palette.
 *  `this` is the indicator definition (color/type available). */
function defaultLineRender(ctx, v, h, s) {
  if (!v) return;
  const PAL = ["#38bdf8", "#a78bfa", "#34d399", "#f87171", "#facc15", "#f472b6", "#60a5fa"];
  const c0 = (s && s.color) || this.color || "#38bdf8";
  const one = (arr, color) => {
    ctx.strokeStyle = color;
    ctx.lineWidth = 1.6;
    ctx.beginPath();
    let started = false;
    for (let i = h.firstIdx; i <= h.lastIdx; i++) {
      const val = arr[i];
      if (val == null || (typeof val === "number" && !isFinite(val))) { started = false; continue; }
      const x = h.indexToX(i);
      const y = this.type === "pane" ? h.paneToY(val) : h.priceToY(val);
      if (!started) { ctx.moveTo(x, y); started = true; }
      else ctx.lineTo(x, y);
    }
    ctx.stroke();
  };
  if (Array.isArray(v)) { one(v, c0); return; }
  let ci = 0;
  for (const key in v) {
    if (!Object.prototype.hasOwnProperty.call(v, key)) continue;
    if (!Array.isArray(v[key])) continue;
    one(v[key], ci === 0 ? c0 : PAL[ci % PAL.length]);
    ci++;
  }
}

/** Compile the file and apply it to the ACTIVE pane's chart (editor → open chart) */
function applyFile(f, activate) {
  const ch = aChart();
  if (!ch) return false;
  const r = compileScript(f.code, function (...args) {
    log("info", f.fileName + ": " + args.map(String).join(" "));
  });
  if (r.error || !r.def) {
    log("err", f.fileName + ": " + r.error);
    return false;
  }
  /* If the user does not write render() we draw the lines automatically — the indicator always works
     (calculate alone is enough: each series is drawn as a line in a default or declared color) */
  if (typeof r.def.render !== "function" && typeof r.def.calculate === "function")
    r.def.render = defaultLineRender;
  const g = guardDef(f, r.def);
  /* User request: the thumbnail must show the indicator actually drawn — we mark the moment of the first successful draw
     so the capture happens after the indicator is really on the chart, not before */
  if (f.kind === "indicator" && typeof g.render === "function") {
    const drawnRender = g.render;
    g.render = function (ctx, v, h, s) {
      if (v) f.__drawnOnce = true;
      return drawnRender.call(this, ctx, v, h, s);
    };
  }
  if (f.kind === "indicator") {
    ch.addIndicator(g, { onEdit: function () { openFile(f.id); } });
  } else {
    ch.addDrawingTool(g);
    if (activate) ch.setTool(f.id);
  }
  return true;
}

function setEnabled(id, v) {
  const f = files.find((x) => x.id === id);
  if (f) { f.enabled = v; scheduleSave(); renderTabs(); renderRunBtn(); }
}

/** ▶ Run: compile + apply + set state */
function runFile(id, activate) {
  if (activate === undefined) activate = true;
  const f = files.find((x) => x.id === id);
  if (!f) return;
  const ok = applyFile(f, activate);
  if (!ok) return;
  log("ok", f.kind === "indicator"
    ? "▶ Applied indicator " + f.fileName + " to the chart"
    : "▶ Registered tool " + f.fileName + (activate ? " — click the chart to draw" : ""));
  f.enabled = true;
  /* User request: no screenshot is ever captured on run — the image is captured on save only */
  editedIds.delete(id); /* the new code is now the displayed one */
  scheduleSave(); renderTabs(); renderRunBtn();
}

/* ═══ Thumbnail: captured on save only (user request) ═══
   No capture before saving — not on run and not on autosave while typing.
   If the indicator runs on the chart we wait for its first real draw (up to ~10 seconds) so the
   picture is clean and only its own; if it does not run, we capture right after the save settles */
var __thumbSent = {}, __thumbTries = {};
function scheduleThumbCapture(fileName, kind, f) {
  try {
    if (!window.__BADI_EMBEDDED) return;
    if (!fileName || kind === "tool") return;   /* Tools need no image */
    const key = String(fileName).toLowerCase();
    if (__thumbSent[key]) return;
    __thumbSent[key] = true;
    const started = Date.now();
    const poll = setInterval(function () {
      try {
        /* Runs on the chart: wait for the first real draw — does not run: instant capture, no waiting */
        if (f && f.enabled && !(f.__drawnOnce) && Date.now() - started < 10000) return;
        clearInterval(poll);
        /* Small grace period until the frame completes on the chart */
        setTimeout(function () { badiSend("badi-thumb", String(fileName)); }, 400);
      } catch (e) { try { clearInterval(poll); } catch (e2) {} }
    }, 250);
  } catch (e) {}
}

/** ⏻ Run/stop toggle */
function toggleFile(id) {
  const f = files.find((x) => x.id === id);
  const ch = aChart();
  if (!f || !ch) return;
  if (!f.enabled) {
    const ok = applyFile(f, f.kind === "tool");
    if (!ok) return;
    log("ok", "⏻ Started " + f.fileName);
    setEnabled(id, true);
  } else {
    if (f.kind === "indicator") {
      /* v3.0.89 (أمر المالك: «لا نريدها ان تحذف قائمة المؤشرات من على الشارت
         بل يجب ان يكونو منطفئين فقط»): الإطفاء يُخفي ولا يحذف — المؤشر يبقى
         مرصودًا في قائمة مؤشرات الشارت (خافتًا)، بلا حساب ولا رسم ولا إشارات،
         حتى يُشغَّل من جديد */
      ch.setIndicatorVisible(f.id, false);
      if (window.__badiNotifyIndVis) { try { window.__badiNotifyIndVis(ch, f.id); } catch (e) {} }
    } else {
      ch._instanceTools = (ch._instanceTools || []).filter((t) => t.id !== f.id);
      if (ch._customTools) delete ch._customTools[f.id];
      if (ch.activeTool === f.id) ch.setTool("cursor");
    }
    log("info", "⏻ Stopped " + f.fileName + " — still listed on the chart (off)");
    setEnabled(id, false);
  }
}

function deleteFile(id) {
  const f = files.find((x) => x.id === id);
  if (!f) return;
  if (!window.confirm("Permanently delete file " + f.fileName + "?")) return;
  const ch = aChart();
  if (ch && f.enabled) {
    if (f.kind === "indicator") ch.removeIndicator(f.id);
    else {
      ch._instanceTools = (ch._instanceTools || []).filter((t) => t.id !== f.id);
      if (ch._customTools) delete ch._customTools[f.id];
      if (ch.activeTool === f.id) ch.setTool("cursor");
    }
  }
  files = files.filter((x) => x.id !== id);
  if (activeId === id) activeId = files.length ? files[0].id : null;
  dirtyIds.delete(id); editedIds.delete(id);
  curCodeId = null;
  scheduleSave(); renderTabs(); renderEdBar(); renderCodeArea();
  log("info", "🗑 Deleted file " + f.fileName);
}

/* ═══════════ v3.0.39 (owner request): MY TOOLS — قائمة يملؤها المالك بنفسه ═══════════
   «ضف زر الادوات جنب زر تلجرام عندما يضغط عليه تضهر اسم الاداة اضافة او حذف من الشارت
   اي اداة يبرمجها يستطيع ان يضيفها في القائمة الان ضع تلك القائمة فارغة المستخدم هو لي
   يملئاها» + «هناك شيئ في شريط المحرر عندما يختار المستخدم انشاء اداة بدل مؤشر يضهر زر
   اضافة تلك الاداة الى قائمة الادوات … لا تضهر تلقيا فقط عندما يختار انشاء اداة واذا لم
   يضفها الى قائمة الادوات عبر ذالك الزر لا تضاف تلقائا اوك هو لي يضيفها».
   القواعد المبنية في هذا الكود حرفيًا:
   • القائمة تبدأ فارغة تمامًا ولا تُملأ إلا بزر «إضافة إلى أدواتي» في شريط المحرر
     الذي يظهر فقط عندما يكون الملف المفتوح أداة رسم — إنشاء أداة لا يضيفها تلقائيًا
     أبدًا، والمؤشر لا يظهر له الزر أبدًا.
   • زر «أدواتي» (الشريط العلوي جنب بوت تلجرام) يفتح البطاقة: كل أداة باسمها مع
     إضافة إلى الشارت / حذف من الشارت، و× صغيرة لإزالتها من القائمة فقط
     (ملفها يبقى في المحرر).
   • حذف ملف الأداة من المحرر لا يحذفه من القائمة — الصف يظهر «الملف محذوف»
     ويبقى لحين يزيله المالك بزر ×. */
const MY_TOOLS_KEY = "badiMyToolsV1";
let myTools = [];   /* [{id, name}] — بترتيب إضافة المالك نفسه */
function loadMyTools() {
  try {
    const raw = JSON.parse(localStorage.getItem(MY_TOOLS_KEY) || "[]");
    myTools = Array.isArray(raw) ? raw.filter((x) => x && typeof x.id === "string") : [];
  } catch (e) { myTools = []; }
}
function saveMyTools() {
  try { localStorage.setItem(MY_TOOLS_KEY, JSON.stringify(myTools)); } catch (e) {}
}
function isToolInMyTools(id) { return myTools.some((t) => t.id === id); }
function addToolToMyTools(f) {
  if (!f || f.kind !== "tool" || isToolInMyTools(f.id)) return false;
  myTools.push({ id: f.id, name: f.fileName });
  saveMyTools(); renderMyToolsMenu(); renderEdBar();
  return true;
}
function removeToolFromMyTools(id) {
  const n = myTools.length;
  myTools = myTools.filter((t) => t.id !== id);
  if (myTools.length !== n) { saveMyTools(); renderMyToolsMenu(); renderEdBar(); }
}
/* صف القائمة: إضافة الأداة إلى الشارت أو حذفها منه — نفس مسار المحرر حرفيًا (toggleFile) */
function myToolsToggleChart(id) {
  const f = files.find((x) => x.id === id && x.kind === "tool");
  if (!f) { renderMyToolsMenu(); return; }   /* الملف محذوف — لا شيء يُطبق */
  toggleFile(f.id);
  renderMyToolsMenu();
}
function renderMyToolsMenu() {
  const box = $("mtList"), desc = $("mtDesc"), ttl = $("mtTitle");
  if (!box) return;
  const ar = window.__BADI_LANG__ === "ar";
  if (ttl) ttl.textContent = ar ? "أدواتي" : "My tools";
  /* v3.0.40: زر × رأس البطاقة — تلميحه يتبع لغة التطبيق مثل بقية نصوص البطاقة */
  const mtx = $("mtClose");
  if (mtx) mtx.title = ar ? "إغلاق البطاقة" : "Close";
  if (desc) desc.textContent = ar
    ? "قائمة تملؤها أنت بنفسك: أنشئ أداة من المحرر (أداة رسم) ثم اضغط زر «إضافة إلى أدواتي» في شريط المحرر — لا شيء يُضاف تلقائيًا أبدًا. هنا يظهر اسم كل أداة وأمامه إضافتها إلى الشارت أو حذفها منه."
    : "A list you fill yourself: create a drawing tool in the editor then press “Add to my tools” in the editor bar — nothing is ever added automatically. Each tool shows its name with add-to / remove-from the chart.";
  if (!myTools.length) {
    box.innerHTML = '<div class="mt-empty">' + (ar
      ? "القائمة فارغة الآن — أنت من يملؤها.<br>أنشئ أداة من المحرر (أداة رسم) واضغط زر «إضافة إلى أدواتي» في شريط المحرر لتظهر هنا."
      : "The list is empty — you are the one who fills it.<br>Create a drawing tool in the editor and press “Add to my tools” in the editor bar to see it here.") + "</div>";
    return;
  }
  box.innerHTML = myTools.map((t) => {
    const f = files.find((x) => x.id === t.id && x.kind === "tool");
    const nm = esc((f && f.fileName) || t.name || t.id);
    const xTitle = ar ? "إزالة من القائمة (الملف يبقى في المحرر)" : "Remove from the list (the file stays in the editor)";
    if (!f) return '<div class="mt-row"><span class="mt-name" dir="ltr">' + nm + "</span>"
      + '<span class="mt-state missing">' + (ar ? "الملف محذوف" : "file missing") + "</span>"
      + '<button class="mt-x" data-mtx="' + esc(t.id) + '" title="' + xTitle + '">' + icon("x", 12) + "</button></div>";
    return '<div class="mt-row"><span class="mt-name" dir="ltr" title="' + nm + '">' + nm + "</span>"
      + '<span class="mt-state ' + (f.enabled ? "onchart" : "offchart") + '">' + (f.enabled ? (ar ? "على الشارت" : "on the chart") : (ar ? "خارج الشارت" : "off the chart")) + "</span>"
      + '<button class="mt-toggle ' + (f.enabled ? "del" : "add") + '" data-mtt="' + esc(t.id) + '">'
      + (f.enabled ? icon("x", 11) + (ar ? "حذف من الشارت" : "Remove from chart")
                   : icon("plus", 11) + (ar ? "إضافة إلى الشارت" : "Add to chart")) + "</button>"
      + '<button class="mt-x" data-mtx="' + esc(t.id) + '" title="' + xTitle + '">' + icon("x", 12) + "</button></div>";
  }).join("");
}
/* تسميات ثابتة تتبع لغة التطبيق — تُستدعى عند الإقلاع وعند وصول/تغيير اللغة */
function refreshMyToolsStatic() {
  const ar = window.__BADI_LANG__ === "ar";
  const mb = $("myToolsBtn");
  if (mb) mb.title = ar ? "أدواتي — أضف أو احذف أي أداة من الشارت" : "My tools — add or remove a tool on the chart";
  renderEdBar();
  const mm = $("myToolsModal");
  if (mm && !mm.hidden) renderMyToolsMenu();
}

/* ═══ v3.0.51 (أمر المالك): «جنب زر بوت تلجرام ضف زر اختيار اي نوع شموع» —
   بطاقة «نوع الشموع»: كل الأنواع التي تدعمها مكتبة chart-webgl.js v2.38.2،
   النوع الحالي مُعلَّم، والاختيار يُطبَّق فورًا على كل اللوحات ويُحفظ ═══ */
function renderCtCard() {
  const ar = window.__BADI_LANG__ === "ar";
  $("ctTitle").textContent = ar ? "نوع الشموع" : "Candle type";
  $("ctDesc").textContent = ar
    ? "اختر شكل الشموع الذي يُرسم به الشارت — يُطبَّق فورًا على كل اللوحات المفتوحة ويُحفظ للجلسات القادمة."
    : "Pick the style the candles are drawn with — applied at once to every open chart and remembered for the next sessions.";
  $("ctList").innerHTML = CT_LIST.map(function (t) {
    return '<button class="opt' + (t.id === CT_TYPE ? " on" : "") + '" data-ct="' + t.id + '">'
      + '<span class="oicon">' + icon(t.ic, 22) + '</span><b>' + esc(ar ? t.ar : t.en) + '</b></button>';
  }).join("");
}
function refreshCtStatic() {
  const ar = window.__BADI_LANG__ === "ar";
  const b = $("ctBtn");
  if (b) b.title = ar ? "نوع الشموع — اختر شكل رسم الشموع في كل الشارتات" : "Candle type — choose how the candles are drawn on every chart";
  const m = $("ctModal");
  if (m && !m.hidden) renderCtCard();
}



/** Create file with the name the user typed — indicator waits for ▶, tool activates immediately */
function createFile(kind, name) {
  const f = makeFile(kind, name);
  let enabled = false;
  const ch = aChart();
  if (ch && kind === "tool") {
    const r = compileScript(f.code);
    if (r.def && !r.error) {
      const g = guardDef(f, r.def);
      ch.addDrawingTool(g);
      ch.setTool(f.id);
      enabled = true;
    }
  }
  f.enabled = enabled;
  files.push(f);
  closeNewModal();
  scheduleSave();
  openFile(f.id);   /* Opens the editor on the new file right after the steps finish */
  if (kind === "tool") {
    log("ok", enabled
      ? "✦ Tool " + f.fileName + " created and activated — click the chart to draw"
      : "✦ Tool " + f.fileName + " created — press ▶ Run after editing");
  } else {
    log("info", "✦ " + f.fileName + " created — edit the code then press ▶ Run to apply it");
  }
}

function openFile(id) {
  const f = files.find((x) => x.id === id);   /* findFile unavailable here — BRIDGE_POST lives inside the IIFE */
  if (f && f.kind === "badi") { requestBadiOpen(f); return; }   /* .badi: decrypt instead of opening it in the editor */
  activeId = id;
  const wasOpen = editorOpen;
  editorOpen = true;
  curCodeId = null;
  renderTabs(); renderEdBar(); renderCodeArea();
  if (!wasOpen) { renderEdToggle(); applyEdW(); window.dispatchEvent(new Event("resize")); }
  if (monacoReady && ed) ed.focus();
}

/* ═════ BADI: open an encrypted indicator from the BadiCharts list — decrypted inside the app with its key ═════ */
function requestBadiOpen(f) {
  if (!window.__BADI_EMBEDDED) { log("err", "BADI works inside the desktop app only"); return; }
  const base = String(f.fileName || "").replace(/\.badi$/i, "");
  const twin = files.find((x) => x.kind !== "badi" && String(x.fileName || "").toLowerCase() === (base + ".js").toLowerCase());
  if (twin) { openFile(twin.id); return; }   /* A source file with the same name exists — open the source directly */
  badiSend("badi-open", f.fileName);
}

/* ═══════════ Save ═══════════ */
/* v3.0.48: رسم زر الحفظ بحالة الهدوء (أيقونة الحفظ بلونه الطبيعي) — تُستعمل
   في الإقلاع وrenderEdBar ورجوع علامة الصح بعد 3 ثوانٍ، حتى لا يبقى الزر
   أخضر لو أعاد موقع آخر رسم الزر داخل نافذة الـ3 ثوانٍ */
function paintSaveBtnIdle() {
  clearTimeout(saveBtnBackT);
  saveBtnBackT = 0;
  const sb = $("saveBtn");
  if (sb) { sb.innerHTML = icon("save", 13); sb.classList.remove("save-ok"); }
}
function scheduleSave() {
  clearTimeout(saveTimer);
  saveTimer = setTimeout(function () { saveFiles(files); }, 700);
}
function saveNow() {
  saveFiles(files);
  dirtyIds.clear();
  renderTabs();
  /* v3.0.48 (أمر المالك): «زر حفض المؤشر في شريط المحرر الداخلي خليه يضهر تفاعل
     مثلا يصبح علامة صح لمدة 3 ثواني لكي يعرف انه تم حفضه» — عند كل حفظ يتحول
     الزر لعلامة صح خضراء بحركة pop لمدة 3 ثوانٍ كاملة ثم يرجع لأيقونة الحفظ
     تلقائيًا؛ النقر المتكرر يجدد المدة بلا تراكم مؤقتات. عرض فقط — لا مساس
     لمسار الحفظ ولا لبيانات الملفات إطلاقًا. ═══ */
  try {
    const sb = $("saveBtn");
    if (sb) {
      clearTimeout(saveBtnBackT);
      sb.innerHTML = '<span class="save-ok-ico">' + icon("check", 13) + '</span>';
      sb.classList.add("save-ok");
      saveBtnBackT = setTimeout(paintSaveBtnIdle, 3000);
    }
  } catch (e) {}
  /* Indicator screenshot on explicit save (user request): save = shot, no save = no shot */
  try {
    const sf = activeFile();
    if (sf && sf.kind !== "tool" && sf.fileName) {
      delete __thumbSent[String(sf.fileName).toLowerCase()];
      scheduleThumbCapture(sf.fileName, sf.kind, sf);
    }
  } catch (e) {}
  log("ok", "💾 All files saved in your browser");
}

/* ═══════════ Code editing ═══════════ */
function onChangeCode(v) {
  const f = activeFile();
  if (!f) return;
  f.code = v;
  dirtyIds.add(f.id);
  editedIds.add(f.id);
  scheduleSave();
  renderTabs(); renderRunBtn();
}

/* ───────────── Monaco editor (plain-text fallback) ───────────── */
let ed = null, monacoReady = false, fbTa = null, curCodeId = null, suppressModel = false, monacoTimer = 0, monacoLoading = false;
/* Three mirrors — if one is blocked or slow on the user's network the next is
   tried automatically, so the editor can never die because of one CDN. */
const MONACO_CDNS = [
  "https://cdn.jsdelivr.net/npm/monaco-editor@0.52.2/min/vs",
  "https://unpkg.com/monaco-editor@0.52.2/min/vs",
  "https://cdnjs.cloudflare.com/ajax/libs/monaco-editor/0.52.2/min/vs"
];
let monacoCdnIdx = 0;
function monacoMin() { return MONACO_CDNS[monacoCdnIdx].replace(/\/vs$/, ""); }

/* Monaco loads lazily — only when the editor is opened for the first time */
function monacoWait(on) {
  const host = $("codeHost");
  if (!host) return;
  if (host.style.position !== "relative") host.style.position = "relative";
  let d = document.getElementById("monacoWait");
  if (on && !d) {
    d = document.createElement("div");
    d.id = "monacoWait";
    d.style.cssText = "position:absolute;inset:0;display:grid;place-items:center;align-content:center;gap:10px;color:var(--accent-t);font-size:12px;z-index:5;pointer-events:none";
    d.innerHTML = '<div class="spin"></div><div>Loading editor&hellip;</div>';
    host.appendChild(d);
  } else if (!on && d) d.remove();
}
function ensureMonaco() {
  if (monacoReady || fbTa || monacoLoading || !editorOpen) return;
  monacoLoading = true;
  monacoWait(true);
  /* Monaco worker proxy (required when Monaco is on a CDN): Chromium forbids
     creating a Worker straight from a cross-origin URL, so we hand Monaco a
     blob: worker that importScripts the real workerMain.js from the CDN.
     The CSP already allows worker-src blob: ("workers stay blob-only") and
     script-src https://cdn.jsdelivr.net for the importScripts inside it. */
  try {
    if (!window.MonacoEnvironment) {
      window.MonacoEnvironment = {
        getWorkerUrl: function () {
          /* baseUrl must be the /min/ root — the module ids already carry the
             vs/ prefix. With baseUrl .../min/vs/ the worker resolved
             .../min/vs/vs/... and every language worker died. */
          var min = monacoMin();
          var code = "self.MonacoEnvironment={baseUrl:'" + min + "/'};" +
                     "importScripts('" + min + "/vs/base/worker/workerMain.js');";
          return URL.createObjectURL(new Blob([code], { type: "text/javascript" }));
        }
      };
    }
  } catch (e) {}
  loadMonacoLoader();
}

/* Load loader.js — on failure the next mirror is tried, and only after all of
   them does the editor fall back to the plain textarea. */
function loadMonacoLoader() {
  const s = document.createElement("script");
  s.src = MONACO_CDNS[monacoCdnIdx] + "/loader.js";
  s.onload = function () { initMonaco(); };
  s.onerror = function () { monacoNextCdn("loader.js failed"); };
  document.head.appendChild(s);
}
function monacoNextCdn(why) {
  monacoCdnIdx++;
  if (monacoCdnIdx < MONACO_CDNS.length) {
    console.warn("[BadiCharts] Monaco mirror failed (" + why + ") — trying the next one…");
    loadMonacoLoader();
    return;
  }
  monacoLoading = false;
  monacoWait(false);
  console.error("[BadiCharts] Monaco failed to load from all mirrors — plain text editor");
  console.log("BADI::editorEngine textarea");
  fallbackTextarea();
}

function initMonaco() {
  if (typeof window.require !== "function") { monacoNextCdn("loader broken"); return; }
  try {
    window.require.config({ paths: { vs: MONACO_CDNS[monacoCdnIdx] } });
  } catch (e) { monacoNextCdn("config failed"); return; }
  monacoTimer = setTimeout(function () { monacoNextCdn("timeout"); }, 15000);
  window.require(["vs/editor/editor.main"], function () {
    clearTimeout(monacoTimer);
    bootMonaco();
  }, function () {
    clearTimeout(monacoTimer);
    monacoNextCdn("editor.main failed");
  });
}
function bootMonaco() {
  monacoWait(false);
  if (monacoReady) return;
  if (typeof monaco === "undefined") { fallbackTextarea(); return; }
  /* Define the app themes explicitly — applyAppTheme may have set
     __BADI_MONACO_THEME__ before Monaco was loaded, so the theme name
     points to a theme that was never actually defined. We define it
     here again now that monaco is available. */
  try {
    if (window.__badiThemeKit && window.__BADI_APP_THEME__) {
      var _t = window.__BADI_APP_THEME__;
      if (_t && _t.c) {
        var _mt = window.__badiThemeKit.monTheme(_t);
        if (_mt) {
          monaco.editor.defineTheme(_t.dark ? "badi-app-dark" : "badi-app-light", _mt);
          /* Also define the opposite theme for when the user toggles */
          var _t2 = { dark: !_t.dark, c: _t.c, lang: _t.lang };
          var _mt2 = window.__badiThemeKit.monTheme(_t2);
          if (_mt2) monaco.editor.defineTheme(_t2.dark ? "badi-app-dark" : "badi-app-light", _mt2);
          /* The editor wears the app colors — even if the bridge never pushed the theme */
          if (!window.__BADI_MONACO_THEME__)
            window.__BADI_MONACO_THEME__ = _t.dark ? "badi-app-dark" : "badi-app-light";
        }
      }
    }
  } catch (e) {}
  try { if (window.__badiDefineMonThemes) window.__badiDefineMonThemes(); } catch (e) {}
  /* Last-resort theme — the same colors as the dark app (bg #000000 / card #0A0A0A
     and the app accents) so the editor always looks like part of the app */
  monaco.editor.defineTheme("badi-dark", {
    base: "vs-dark", inherit: true,
    rules: [
      { token: "comment", foreground: "6b7280", fontStyle: "italic" },
      { token: "keyword", foreground: "14b8f5" },
      { token: "number", foreground: "3b8bff" },
      { token: "string", foreground: "a5d6a7" },
      { token: "type.identifier", foreground: "3b6cf5" },
      { token: "delimiter", foreground: "cfd2da" }
    ],
    colors: {
      "editor.background": "#0A0A0A",
      "editor.foreground": "#e6e9ef",
      "editorLineNumber.foreground": "#3f4654",
      "editorLineNumber.activeForeground": "#14B8F5",
      "editor.selectionBackground": "#3B8BFF55",
      "editor.lineHighlightBackground": "#151518",
      "editorCursor.foreground": "#14B8F5",
      "editorIndentGuide.background1": "#1F1F23",
      "editorGutter.background": "#0A0A0A"
    }
  });
  try {
  ed = monaco.editor.create($("codeHost"), {
    value: "",
    language: "javascript",
    lineNumbers: "on",
    theme: (function () {
      /* The editor wears the app colors: the theme the bridge pushed, else the
         boot theme colors (badi-app-*), else the app-like badi-dark */
      return window.__BADI_MONACO_THEME__ ||
        (window.__BADI_APP_THEME__ ? (window.__BADI_APP_THEME__.dark ? "badi-app-dark" : "badi-app-light") : "") ||
        "badi-dark";
    })(),
    fontSize: 13,
    lineHeight: 20,
    fontFamily: "ui-monospace, SFMono-Regular, Menlo, Consolas, monospace",
    minimap: { enabled: false },
    scrollBeyondLastLine: false,
    automaticLayout: true,
    tabSize: 2,
    wordWrap: "on",
    renderLineHighlight: "all",
    smoothScrolling: true,
    cursorBlinking: "smooth",
    padding: { top: 10, bottom: 10 },
    scrollbar: { verticalScrollbarSize: 9, horizontalScrollbarSize: 9 },
    overviewRulerLanes: 0,
    hideCursorInOverviewRuler: true,
    overviewRulerBorder: false,
    bracketPairColorization: { enabled: true }
  });
  } catch (e) {
    console.error("[BadiCharts] Monaco failed to start (" + e.message + ") — plain text editor");
    console.log("BADI::editorEngine textarea");
    fallbackTextarea();
    return;
  }
  ed.onDidChangeModelContent(function () {
    if (!suppressModel) onChangeCode(ed.getValue());
  });
  monacoReady = true;
  console.log("BADI::editorEngine monaco");
  /* Safety net: if Monaco reports ready but nothing rendered, go plain text */
  setTimeout(function () {
    if (fbTa || !monacoReady) return;
    if (!document.querySelector("#codeHost .monaco-editor")) {
      try { ed.dispose(); } catch (e2) {}
      ed = null; monacoReady = false;
      console.log("BADI::editorEngine textarea");
      fallbackTextarea();
    }
  }, 3000);
  curCodeId = null;
  const f = activeFile();
  if (f) editorSetCode(f.code, f.id);
}
function fallbackTextarea() {
  monacoWait(false);
  if (monacoReady || fbTa) return;
  fbTa = document.createElement("textarea");
  fbTa.className = "code-ta";
  fbTa.dir = "ltr";
  fbTa.spellcheck = false;
  fbTa.addEventListener("input", function () { onChangeCode(fbTa.value); });
  fbTa.addEventListener("keydown", function (e) {
    if (e.key === "Tab") {
      e.preventDefault();
      fbTa.setRangeText("  ", fbTa.selectionStart, fbTa.selectionEnd, "end");
      onChangeCode(fbTa.value);
    }
  });
  $("codeHost").appendChild(fbTa);
  curCodeId = null;
  const f = activeFile();
  if (f) editorSetCode(f.code, f.id);
}
function editorSetCode(code, id) {
  if (curCodeId === id) return;
  curCodeId = id;
  if (monacoReady && ed) {
    suppressModel = true;
    ed.setValue(code);
    suppressModel = false;
    ed.setScrollTop(0);
  } else if (fbTa) {
    fbTa.value = code;
  }
}

/* ═══════════ Multi-chart engine: every chart panel fully independent ═══════════ */
/** Wire one BadiCharts instance: perf throttle, settings card, delete-sync, shortcuts */
function setupChart(ch, p) {
  try {
    /* v3.0.58: a NEW pane inherits the saved candle WICK color — applyChartColors
       runs at boot and on every change, but a pane born later would silently
       drop the custom wick (viewSettings.wickColor defaults to null = follow
       candle colors). The border needs nothing here: the GL patch reads the
       page-level __BADI_CANDLE_COLORS__ at draw time.
       v3.0.66: the same block now recomputes the library's ONE-color wick key
       from the mirror map (single wick, else the shared value when wickUp ===
       wickDown, else null) so a late pane follows the per-direction card too —
       the per-direction painting itself is page-level through the GL patch. */
    var __cc0 = window.__BADI_CANDLE_COLORS__;
    if (__cc0 && ch.viewSettings) {
      var __vw0 = __cc0.wick || ((__cc0.wickUp && __cc0.wickDown && __cc0.wickUp === __cc0.wickDown) ? __cc0.wickUp : null);
      ch.viewSettings.wickColor = __vw0;
    }
  } catch (e) {}
  try {
    if (window.__BADI_EMBEDDED) {
      /* v3.0.56 (owner request: «التطبيق لا يستطيع العمل تحت السرعة مثلا المستخدم
         حرك الفارة بسرعة الى زر ما ذلك لا يعمل في تلك اللحضة وقد يحدث بلوك نحن
         نريده ان يكون خفيف في الاستخدام دون ما يحدث لاج»): كان wake() يستمع
         لـ mousemove على مستوى النافذة كلها — كل حركة سريعة فوق الأزرار أو
         اللوحات أو قائمة العملات كانت تُبقي كل لوحات الشارت تعيد الرسم 30 مرة
         في الثانية، فرمز المستخدم نحو زر ما فلا يستجيب في تلك اللحظة وقد
         يتجمّد. الآن:
         • mousemove يستيقظ فقط عندما يكون المؤشر فعلًا فوق لوحة الشارت
           (canvas/pane) — التقاطع يبقى بنعومة 33ms فوق الشارت كما هو.
         • فوق أي سطح آخر (أزرار/قوائم/محرر): نبضات السعر ترسم بإيقاع خفيف
           100ms فقط، وبعد 600ms سكون يعود 150ms — الخيط الرئيسي للصفحة
           يتنفس فتستجيب الأزرار فورًا.
         • mousedown/wheel/touch/keydown تظل تستيقظ فوق الشارت فقط، وسلوك
           الرسم الأصلي (33 → 150 بعد سكون 600ms) محفوظ حرفيًا فوق الشارت. */
      ch._renderThrottleMs = 33;
      ch.__ptrOnChart = true;
      let idleT = 0;
      const wake = function () {
        ch._renderThrottleMs = 33;
        clearTimeout(idleT);
        idleT = setTimeout(function () { ch._renderThrottleMs = 150; }, 600);
      };
      const wakeSoft = function () {
        if (ch._renderThrottleMs !== 100) ch._renderThrottleMs = 100;
        clearTimeout(idleT);
        idleT = setTimeout(function () { ch._renderThrottleMs = 150; }, 600);
      };
      const isChartTarget = function (ev) {
        try {
          var t = ev && ev.target;
          return !!(t && t.closest && t.closest("canvas, .pane, .pane-cv"));
        } catch (e) { return false; }
      };
      window.addEventListener("mousemove", function (ev) {
        ch.__ptrOnChart = isChartTarget(ev);
        if (ch.__ptrOnChart) wake();
      }, { passive: true });
      ["mousedown", "wheel", "touchstart", "touchmove", "keydown"].forEach(function (ev) {
        window.addEventListener(ev, function (e) { if (isChartTarget(e)) wake(); }, { passive: true });
      });
      const origUpdate = ch.update.bind(ch);
      ch.update = function (c) {
        try { (ch.__ptrOnChart ? wake : wakeSoft)(); } catch (e) { }
        return origUpdate(c);
      };
      wake();
    }
  } catch (e) {}

  /* Settings card ⚙ supports any key in settings (not only the built-in ones).
     User request: the indicator main color is always shown as the FIRST color field
     in the settings card so the user can change it directly from ⚙.
     User request (colors): the card also carries the CHART colors — candles,
     background, grid and borders — exactly the values the Chart Colors panel
     edits, so both stay in sync through chartColors + applyChartColors(). */
  const CARD_COLOR_MAP = { __bull: "bull", __bear: "bear", __bg: "bg", __grid: "grid", __bord: "axisBorder",
                           __wick: "wick", __cbord: "candleBorder" };
  ch._openSettingsCard = function (id, state) {
    const st = state || {};
    const s = st.settings || {};
    const def = st.def || {};
    const ar = window.__BADI_LANG__ === "ar";
    const fields = [];
    /* The indicator color field always appears first (user request) */
    fields.push({ key: "__color", label: ar ? "لون المؤشر" : "color", type: "color",
                  value: getIndicatorColor(id), __badiColor: true });
    for (const key of Object.keys(s)) {
      const v = s[key];
      if (typeof v === "number") fields.push({ key: key, label: key, type: "number", value: v });
      else if (typeof v === "string" && v.indexOf("#") === 0) fields.push({ key: key, label: key, type: "color", value: v });
      else fields.push({ key: key, label: key, type: "text", value: String(v) });
    }
    /* Chart colors (user request) — current value: saved user color, else the
       live theme color of THIS chart pane */
    const th = this.theme || {};
    const cc = (k, d) => {
      const v = chartColors[k];
      if (typeof v === "string" && v) return v;
      const t = th[k];
      return (typeof t === "string" && t) ? t : d;
    };
    const CCF = [
      { key: "__bull", ar: "الشمعة الصاعدة", en: "Bull candle" },
      { key: "__bear", ar: "الشمعة الهابطة", en: "Bear candle" },
      /* v3.0.58 (owner: «ذيل الشمعة بلون مختلف وجسمها بلون مختلف وايطارها بلون
         مختلف») — the wick and the candle border join the card. The wick rides
         the library's viewSettings.wickColor (null = follow candle colors), the
         border is page-level through the GL instanced patch. */
      { key: "__wick", ar: "ذيل الشمعة",  en: "Candle wick" },
      { key: "__cbord", ar: "إطار الشمعة", en: "Candle border" },
      { key: "__bg",   ar: "الخلفية",        en: "Background" },
      { key: "__grid", ar: "الشبكة",         en: "Grid" },
      { key: "__bord", ar: "الحدود",         en: "Borders" }
    ];
    CCF.forEach(function (c) {
      fields.push({ key: c.key, label: ar ? c.ar : c.en, type: "color", __badiColor: true,
                    __badiCk: CARD_COLOR_MAP[c.key],
                    value: cc(CARD_COLOR_MAP[c.key],
                              c.key === "__bull" || c.key === "__wick" || c.key === "__cbord" ? (th.bull || "#22C55E") :
                              c.key === "__bear" ? "#EF4444" :
                              c.key === "__bg" ? "#000000" : "#1F1F23") });
    });
    this.settingsCard = {
      id: id,
      x: this.chartLeft + 60,
      y: this.chartTop + 60,
      w: 240,
      h: 36 + fields.length * 30 + 40,
      fields: fields,
      title: (st.def && st.def.label) || id,
      draft: Object.assign({}, s)
    };
  };
  /* Apply the card extras on Save (user request): the indicator color through the
     same path as the Chart Colors panel, and the chart-wide colors through
     chartColors + applyChartColors() so every pane follows. */
  ch._applySettingsCard = function (id, extra) {
    if (!extra) return;
    try {
      if (typeof extra.__color === "string" && extra.__color.trim()) {
        setIndicatorColor(id, extra.__color.trim());
      }
    } catch (e) {}
    let touched = false;
    for (const k in extra) {
      if (k === "__color" || k.indexOf("__") !== 0) continue;
      const ck = CARD_COLOR_MAP[k];
      if (ck && typeof extra[k] === "string" && extra[k].trim()) {
        chartColors[ck] = extra[k].trim();
        touched = true;
      }
    }
    if (touched) { saveChartColors(); applyChartColors(); }
  };
  /* Save path: the library writes EVERY card field into the indicator settings —
     strip the app-level __ fields first, apply them, and keep the indicator
     settings clean. */
  const protoSC = Object.getPrototypeOf(ch);
  const origSetIndSettings = protoSC.setIndicatorSettings.bind(ch);
  ch.setIndicatorSettings = function (id, settings) {
    const extra = {};
    const clean = {};
    let hasExtra = false;
    for (const k in (settings || {})) {
      if (k.charAt(0) === "_" && k.charAt(1) === "_") { extra[k] = settings[k]; hasExtra = true; }
      else clean[k] = settings[k];
    }
    const r = origSetIndSettings(id, clean);
    if (hasExtra) { try { this._applySettingsCard(id, extra); } catch (e) {} }
    return r;
  };
  /* FREE color editor for the card's color fields (user request: colors must be
     chosen freely — ANY of the 16.7 million colors, never a fixed preset list):
     a pure-HTML HSV picker — saturation/brightness square + full rainbow hue
     strip + hex box. Every move applies LIVE: chart-wide fields go through the
     same chartColors + applyChartColors() pipeline the desktop settings panel
     uses; the indicator color goes through setIndicatorColor(). Escape undoes. */
  ch._openBadiColorEditor = function (f) {
    try {
      if (typeof document === "undefined" || !this.settingsCard) return;
      this._closeFieldEditor(false);
      const self = this, sc = this.settingsCard;
      const idx = sc.fields.indexOf(f);
      const fy = sc.y + 36 + Math.max(0, idx) * 30;
      const hostRect = this.canvas.getBoundingClientRect();
      const startVal = /^#[0-9a-fA-F]{6}$/.test(String(f.value)) ? f.value : "#22C55E";

      /* ── color math: hex ⇄ HSV (no dependencies) ── */
      function hexToHsv(hex) {
        const n = parseInt(hex.slice(1), 16);
        const r = ((n >> 16) & 255) / 255, g = ((n >> 8) & 255) / 255, b = (n & 255) / 255;
        const mx = Math.max(r, g, b), mn = Math.min(r, g, b), d = mx - mn;
        let h = 0;
        if (d > 0) {
          if (mx === r) h = ((g - b) / d) % 6;
          else if (mx === g) h = (b - r) / d + 2;
          else h = (r - g) / d + 4;
        }
        if (h < 0) h += 6;
        return { h: h / 6, s: mx === 0 ? 0 : d / mx, v: mx };
      }
      function hsvToHex(h, s, v) {
        const i = Math.floor(h * 6), fr = h * 6 - i;
        const p = v * (1 - s), q = v * (1 - fr * s), t = v * (1 - (1 - fr) * s);
        let r, g, b;
        switch (i % 6) {
          case 0: r = v; g = t; b = p; break;
          case 1: r = q; g = v; b = p; break;
          case 2: r = p; g = v; b = t; break;
          case 3: r = p; g = q; b = v; break;
          case 4: r = t; g = p; b = v; break;
          default: r = v; g = p; b = q;
        }
        const hx = (x) => ("0" + Math.round(x * 255).toString(16)).slice(-2);
        return "#" + hx(r) + hx(g) + hx(b);
      }
      let HSV = hexToHsv(startVal);

      /* ── the popover shell ── */
      const pop = document.createElement("div");
      pop.setAttribute("data-badi-field-editor", "1");
      pop.style.cssText = "position:fixed;z-index:2147483000;width:224px;padding:10px;box-sizing:border-box;"
        + "border-radius:12px;background:#141419;border:1px solid #2A2A33;"
        + "box-shadow:0 16px 34px -14px rgba(0,0,0,.7);"
        + "font:600 11px/1.3 inherit;color:#E8E8EE;direction:ltr;user-select:none;-webkit-user-select:none;";
      pop.value = startVal;   /* the library may read .value on close — kept in sync below */

      /* saturation (→) / brightness (↑) square */
      const sv = document.createElement("div");
      sv.style.cssText = "position:relative;width:100%;height:132px;border-radius:8px;overflow:hidden;"
        + "cursor:crosshair;border:1px solid #2A2A33;box-sizing:border-box;";
      const svBase = document.createElement("div");
      svBase.style.cssText = "position:absolute;inset:0;";
      const svWhite = document.createElement("div");
      svWhite.style.cssText = "position:absolute;inset:0;background:linear-gradient(to right,#FFFFFF,rgba(255,255,255,0));";
      const svBlack = document.createElement("div");
      svBlack.style.cssText = "position:absolute;inset:0;background:linear-gradient(to top,#000000,rgba(0,0,0,0));";
      const svCur = document.createElement("div");
      svCur.style.cssText = "position:absolute;width:14px;height:14px;border-radius:50%;border:2px solid #FFFFFF;"
        + "box-shadow:0 0 0 1px rgba(0,0,0,.85), inset 0 0 0 1px rgba(0,0,0,.45);"
        + "transform:translate(-50%,-50%);pointer-events:none;";
      sv.appendChild(svBase); sv.appendChild(svWhite); sv.appendChild(svBlack); sv.appendChild(svCur);

      /* hue strip — the full rainbow */
      const hue = document.createElement("div");
      hue.style.cssText = "position:relative;width:100%;height:14px;margin-top:10px;border-radius:7px;"
        + "cursor:crosshair;border:1px solid #2A2A33;box-sizing:border-box;"
        + "background:linear-gradient(to right,#FF0000,#FFFF00,#00FF00,#00FFFF,#0000FF,#FF00FF,#FF0000);";
      const hueCur = document.createElement("div");
      hueCur.style.cssText = "position:absolute;top:50%;width:10px;height:16px;border-radius:5px;"
        + "border:2px solid #FFFFFF;box-shadow:0 0 0 1px rgba(0,0,0,.85);transform:translate(-50%,-50%);pointer-events:none;";
      hue.appendChild(hueCur);

      /* bottom row: live swatch (the box wears the chosen color itself) + hex box */
      const row = document.createElement("div");
      row.style.cssText = "display:flex;align-items:center;gap:8px;margin-top:10px;";
      const swatch = document.createElement("div");
      swatch.style.cssText = "width:30px;height:24px;border-radius:6px;border:1px solid #2A2A33;flex-shrink:0;";
      const hex = document.createElement("input");
      hex.type = "text"; hex.maxLength = 7; hex.spellcheck = false; hex.value = startVal;
      hex.style.cssText = "flex:1;min-width:0;box-sizing:border-box;padding:5px 8px;border-radius:7px;"
        + "border:1px solid #2A2A33;background:#0D0D11;color:#E8E8EE;"
        + "font:600 12px/1 ui-monospace,monospace;outline:none;user-select:text;-webkit-user-select:text;";
      row.appendChild(swatch); row.appendChild(hex);
      pop.appendChild(sv); pop.appendChild(hue); pop.appendChild(row);

      /* ── paint state → visuals + LIVE chart apply (candles recolor instantly) ── */
      let done = false;
      /* v3.0.58: the SAVED value of this chart-color key when the picker opened —
         Escape restores exactly this state (undefined → the override is removed
         and the pure theme returns), so cancelling never writes the effective
         theme color as a fake override (matters for wick/border where "auto"
         and "one color" behave differently). */
      const savedCk = (f.__badiCk && typeof chartColors[f.__badiCk] === "string") ? chartColors[f.__badiCk] : null;
      function restoreSavedCk() {
        if (!f.__badiCk) return;
        try {
          if (savedCk) chartColors[f.__badiCk] = savedCk;
          else delete chartColors[f.__badiCk];
          saveChartColors();
          applyChartColors();
        } catch (e) {}
      }
      function paint(apply) {
        const val = hsvToHex(HSV.h, HSV.s, HSV.v);
        svBase.style.background = "hsl(" + Math.round(HSV.h * 360) + ",100%,50%)";
        svCur.style.left = (HSV.s * 100) + "%";
        svCur.style.top = ((1 - HSV.v) * 100) + "%";
        hueCur.style.left = (HSV.h * 100) + "%";
        swatch.style.background = val;
        pop.value = val;
        if (hex.value.toLowerCase() !== val.toLowerCase()) hex.value = val;
        f.value = val;                    /* live preview inside the card */
        if (apply !== false) {
          if (f.__badiCk) {               /* chart-wide color → the shared pipeline */
            chartColors[f.__badiCk] = val;
            saveChartColors();
            applyChartColors();
          } else if (f.key === "__color") {
            setIndicatorColor(self.settingsCard ? self.settingsCard.id : "", val);
          }
        }
        self.invalidate();
      }
      paint(false);

      /* ── drag handling (removed again on close — no leaks) ── */
      const cleanup = [];
      function bindDrag(el, fn) {
        let on = false;
        const move = function (ev) {
          if (!on) return;
          const r = el.getBoundingClientRect();
          fn((ev.clientX - r.left) / Math.max(1, r.width), (ev.clientY - r.top) / Math.max(1, r.height));
          ev.preventDefault();
        };
        const up = function () { on = false; };
        el.addEventListener("mousedown", function (ev) { on = true; move(ev); ev.preventDefault(); ev.stopPropagation(); });
        window.addEventListener("mousemove", move);
        window.addEventListener("mouseup", up);
        cleanup.push(function () { window.removeEventListener("mousemove", move); window.removeEventListener("mouseup", up); });
      }
      bindDrag(sv, function (nx, ny) {
        HSV.s = Math.max(0, Math.min(1, nx));
        HSV.v = 1 - Math.max(0, Math.min(1, ny));
        paint(true);
      });
      bindDrag(hue, function (nx) {
        HSV.h = Math.max(0, Math.min(1, nx));
        paint(true);
      });

      /* ── close (idempotent — the library may close it too) ── */
      function onKey(ev) {
        if (ev.key === "Escape") {
          ev.preventDefault(); ev.stopPropagation();
          HSV = hexToHsv(startVal);
          paint(false);                   /* visuals back to the opened state */
          restoreSavedCk();               /* and the SAVED state, not a fake override */
          close();
        } else if (ev.key === "Enter") {
          ev.preventDefault(); ev.stopPropagation();
          close();
        }
      }
      function onOutside(ev) {
        if (!pop.parentNode) return;
        if (pop.contains(ev.target)) return;
        close();
      }
      function close() {
        if (done) return;
        done = true;
        while (cleanup.length) { try { cleanup.pop()(); } catch (e) {} }
        try { document.removeEventListener("mousedown", onOutside); } catch (e) {}
        try { document.removeEventListener("keydown", onKey, true); } catch (e) {}
        try { mo.disconnect(); } catch (e) {}
        if (pop.parentNode) pop.parentNode.removeChild(pop);
        if (self._fieldEditor === pop) self._fieldEditor = null;
      }
      const mo = new MutationObserver(function () {
        if (!pop.parentNode) close();     /* the library removed it → release listeners */
      });
      pop.addEventListener("mousedown", function (ev) { ev.stopPropagation(); });
      hex.addEventListener("input", function () {
        let v = hex.value.trim();
        if (v && v.charAt(0) !== "#") v = "#" + v;
        if (/^#[0-9a-fA-F]{6}$/.test(v)) {
          HSV = hexToHsv(v);
          paint(true);
        }
      });
      hex.addEventListener("keydown", function (ev) {
        ev.stopPropagation();
        if (ev.key === "Enter") { ev.preventDefault(); close(); }
        else if (ev.key === "Escape") { ev.preventDefault(); HSV = hexToHsv(startVal); paint(true); close(); }
      });
      document.addEventListener("mousedown", onOutside);
      document.addEventListener("keydown", onKey, true);
      mo.observe(document.body, { childList: true });

      /* ── place the popover next to the clicked field, inside the window ── */
      const PW = 224, PH = 244;
      let px = hostRect.left + sc.x + sc.w + 8;
      if (px + PW > window.innerWidth - 8) px = Math.max(8, hostRect.left + sc.x - PW - 8);
      let py = Math.max(8, Math.min(hostRect.top + fy, window.innerHeight - PH - 8));
      pop.style.left = px + "px";
      pop.style.top = py + "px";
      document.body.appendChild(pop);
      this._fieldEditor = pop;
      hex.focus();
      this.invalidate();
    } catch (e) {}
  };
  const origMouseDown = protoSC.onMouseDown.bind(ch);
  ch.onMouseDown = function (e) {
    try {
      if (this.settingsCard && e && this.canvas) {
        const r = this.canvas.getBoundingClientRect();
        const hit = this._hitSettingsCard(e.clientX - r.left, e.clientY - r.top);
        if (hit && hit.action === "field") {
          const f = this.settingsCard.fields[hit.index];
          if (f && f.__badiColor) { this._openBadiColorEditor(f); return; }
        }
      }
    } catch (err) {}
    return origMouseDown(e);
  };

  /* Delete sync: removing the indicator from the legend card updates the file state */
  const proto = Object.getPrototypeOf(ch);
  const origRemove = proto.removeIndicator.bind(ch);
  ch.removeIndicator = function (id) {
    const r = origRemove(id);
    onRemoved(id);
    return r;
  };

  /* Indicator label readability (owner report): EVERY add path lands here — the library
     dropdown, editor files, encrypted .badi indicators and Python-engine indicators — so one
     wrapper re-fits the label colors to the active theme right after each add. */
  try {
    if (!ch.__badiLabelPatched) {
      ch.__badiLabelPatched = true;
      const origAdd = ch.addIndicator.bind(ch);
      ch.addIndicator = function (...a) {
        const r = origAdd.apply(ch, a);
        if (window.__badiRefitIndicatorLabels) window.__badiRefitIndicatorLabels();
        return r;
      };
    }
  } catch (e) {}

  /* Do not leak chart shortcuts (R / + / - / Delete) while typing in the editor */
  ch.onKeyDown = function (e) {
    const t = e.target;
    const typing = !!t && (t.tagName === "INPUT" || t.tagName === "TEXTAREA" || t.tagName === "SELECT" || t.isContentEditable);
    if (!typing && !e.ctrlKey && !e.metaKey && !e.altKey) proto.onKeyDown.call(this, e);
    else if (e.key === "Escape") { this.activeTool = "cursor"; this.currentDrawing = null; }
  };

  ch.onToolChange(function (tid) {
    tool = tid;
  });
}

function paneHeadHTML(p) {
  const it = BOARD.filter((x) => x.name === p.asset)[0] || {};
  return aflagWrap(it)
    + "<b>" + esc(p.asset) + "</b>"
    + '<span class="pane-tf">' + esc(p.tf) + "</span>"
    + (it.payout ? '<span class="pane-pay">' + Number(it.payout) + "%</span>" : "");
}
function renderPaneHead(i) { const p = panes[i]; if (p && p.head) p.head.innerHTML = paneHeadHTML(p); }
function renderPaneActive() { panes.forEach((p, i) => p.el.classList.toggle("on", i === activePane)); }

/* ═══ v3.0.6 — countdown aligned to the candle's real arrival (owner: «يبدا من
   59 او 60 مثل المنصات») — the CDN library counts last.time + tf − Date.now();
   a broker clock ahead of the machine clock opens the counter at 63. We stamp
   the candle's first-seen second and feed it to the library during the draw. ═══ */
function __badiFixCountdown(chart) {
  try {
    if (!chart || chart.__badiCdFixed) return chart;
    chart.__badiCdFixed = true;
    let stampT = null, stampAt = 0;
    const orig = chart.drawCountdown.bind(chart);
    chart.drawCountdown = function (now) {
      try {
        const cs = this.sim && this.sim.candles, n = cs ? cs.length : 0;
        const tf = Math.round(((this.timeframe && this.timeframe.ms) || 60000) / 1000);
        const last = n ? cs[n - 1] : null;
        if (last && last.time && tf > 0) {
          const nowS = Math.floor(Date.now() / 1000);
          if (last.time !== stampT) { stampT = last.time; stampAt = nowS; }
          if (stampAt !== last.time) {
            last.time = stampAt;
            try { return orig(now); } finally { last.time = stampT; }
          }
        }
      } catch (e) {}
      return orig(now);
    };
  } catch (e) {}
  return chart;
}

/* ═══ v3.0.58 (أمر المالك: «ذيل الشمعة بلون مختلف وجسمها بلون مختلف وايطارها
   بلون مختلف») — GL instanced candle patch. On the WebGL fast path the library
   draws the wick AND the body with ONE color per candle (theme.bull/bear) and
   has no border concept at all — the custom wick only worked on the Canvas2D
   fallback. The page patches _drawCandlesInstanced so that:
     • wick rects wear viewSettings.wickColor (the SAME key the Canvas2D path and
       the library's own settings card use — set by applyChartColors);
     • the body gets a 1-device-pixel border outline (4 thin instanced rects)
       drawn from window.__BADI_CANDLE_COLORS__.border (the «إطار الشمعة» field);
     • body fills keep theme.bull/bear (setTheme — already wired).
   With NO custom colors the ORIGINAL method runs untouched — zero change, zero
   risk, zero extra cost. Colors are parsed to the normalized [r,g,b,a] form the
   instanced buffers use (the library's own parseColor is module-private).
   v3.0.66 (أمر المالك: «بطاقة الاعدادات… لون الشموع باكثر… الايطار بلون والذيل
   بلون والجسم بلون») — PER-DIRECTION colors from the settings card: each candle
   takes wickUp/wickDown and borderUp/borderDown by its own direction, falling
   back to the single wick/border value, then to the library defaults. Any one
   of the six custom colors is enough to arm the patch — and with none of them
   the ORIGINAL method still runs byte-identically. ═══ */
(function () {
  var P = window.BadiCharts && window.BadiCharts.prototype;
  if (!P || typeof P._drawCandlesInstanced !== "function" || P.__badiCandleColors) return;
  var orig = P._drawCandlesInstanced;
  function col4(hex, def) {
    try {
      var h = String(hex || "").trim();
      var m = /^#([0-9a-fA-F]{6})$/.exec(h);
      if (!m) return def || [0, 0, 0, 1];
      var n = parseInt(m[1], 16);
      return [((n >> 16) & 255) / 255, ((n >> 8) & 255) / 255, (n & 255) / 255, 1];
    } catch (e) { return def || [0, 0, 0, 1]; }
  }
  P._drawCandlesInstanced = function (firstIdx, lastIdx, bodyWidthBmp, wickWidthBmp, drawAsLine, fastPriceToY, bars) {
    try {
      var CC = window.__BADI_CANDLE_COLORS__ || null;
      var vs = this.viewSettings || {};
      var wickHex = (CC && CC.wick) || vs.wickColor || null;
      var bordHex = CC ? CC.border : null;
      var wickUHex = CC ? CC.wickUp : null;
      var wickDHex = CC ? CC.wickDown : null;
      var bordUHex = CC ? CC.borderUp : null;
      var bordDHex = CC ? CC.borderDown : null;
      var be = this.ctx && this.ctx.backend;
      if ((!wickHex && !bordHex && !wickUHex && !wickDHex && !bordUHex && !bordDHex) || !be || !be.ready ||
          typeof be.beginInstSegment !== "function" || typeof be.instPush !== "function") {
        orig.apply(this, arguments);
        return;
      }
      var dpr = this.dpr || 1, invDpr = 1 / dpr;
      var bodyWidth = bodyWidthBmp / dpr, wickWidth = wickWidthBmp / dpr;
      var candles = bars || this.sim.candles;
      var bull = col4(this.theme && this.theme.bull, [0, 1, 0, 1]);
      var bear = col4(this.theme && this.theme.bear, [1, 0, 0, 1]);
      var wickCol = wickHex ? col4(wickHex, null) : null;
      var bordCol = bordHex ? col4(bordHex, null) : null;
      var wickUCol = wickUHex ? col4(wickUHex, null) : null;
      var wickDCol = wickDHex ? col4(wickDHex, null) : null;
      var bordUCol = bordUHex ? col4(bordUHex, null) : null;
      var bordDCol = bordDHex ? col4(bordDHex, null) : null;
      var chartLeft = this.chartLeft, chartRight = this.chartRight;
      var seg = be.beginInstSegment([chartLeft, this.priceTop, chartRight - chartLeft, this.priceBottom - this.priceTop]);
      var t = Math.max(invDpr, invDpr);   /* 1 device pixel */
      for (var i = firstIdx; i <= lastIdx; i++) {
        var c = candles[i];
        if (!c) continue;
        var x = this.indexToX(i);
        if (x < chartLeft - bodyWidth || x > chartRight + bodyWidth) continue;
        var yOpen = fastPriceToY(c.open), yClose = fastPriceToY(c.close);
        var yHigh = fastPriceToY(c.high), yLow = fastPriceToY(c.low);
        var isBull = c.close >= c.open;
        var bodyCol = isBull ? bull : bear;
        var cxBmp = Math.round(x * dpr);
        var cx = cxBmp / dpr;
        var wickCenter = cx + wickWidth / 2;
        var wickTop = Math.floor(yHigh * dpr) / dpr;
        var wickBottom = Math.ceil(yLow * dpr) / dpr;
        var wickH = Math.max(invDpr, wickBottom - wickTop);
        /* wick — the candle's OWN direction color (v3.0.66), else the single
           custom color, else the candle color (library behavior) */
        var wickC = isBull ? (wickUCol || wickCol) : (wickDCol || wickCol);
        be.instPush(seg, cx, wickTop, wickWidth, wickH, wickC || bodyCol);
        if (!drawAsLine) {
          var bodyTop = Math.round(Math.min(yOpen, yClose) * dpr) / dpr;
          var bodyBottom = Math.round(Math.max(yOpen, yClose) * dpr) / dpr;
          var bodyH = Math.max(invDpr, bodyBottom - bodyTop);
          var bx = wickCenter - bodyWidth / 2;
          /* body — one instanced rect */
          be.instPush(seg, bx, bodyTop, bodyWidth, bodyH, bodyCol);
          /* border — the candle's OWN direction color (v3.0.66), else the
             single one; a 1-device-pixel outline: 4 thin rects over the body */
          var bordC = isBull ? (bordUCol || bordCol) : (bordDCol || bordCol);
          if (bordC && bodyWidth > 2 * t) {
            be.instPush(seg, bx, bodyTop, bodyWidth, t, bordC);
            if (bodyH > t) be.instPush(seg, bx, bodyTop + bodyH - t, bodyWidth, t, bordC);
            be.instPush(seg, bx, bodyTop, t, bodyH, bordC);
            be.instPush(seg, bx + bodyWidth - t, bodyTop, t, bodyH, bordC);
          }
        }
      }
    } catch (e) {
      try { orig.apply(this, arguments); } catch (e2) {}
    }
  };
  P.__badiCandleColors = true;
})();

/* ═══ v3.0.36 (owner command): candle times display in the USER'S LOCAL timezone.
   The server sends Unix seconds (UTC-based epoch) and stays untouched — the conversion
   happens at DISPLAY time only: this IANA zone is passed to every chart constructor so
   the library renders axis tick marks + the crosshair time label in the user's local
   wall clock (with hour12:false to keep the 24-hour style used everywhere else in the
   app). If the zone cannot be detected the library falls back to its own UTC default. */
const __BADI_LOCAL_TZ = (function () {
  try { return Intl.DateTimeFormat().resolvedOptions().timeZone || null; } catch (e) { return null; }
})();
/* export on window too — BRIDGE_POST (Indicators.render) reads window.__BADI_LOCAL_TZ */
window.__BADI_LOCAL_TZ = __BADI_LOCAL_TZ;

/* ═══ v3.0.83: حارس WebGL — الشموع لا تختفي أبدًا (أمر المالك: «قلنا يجب
   ان لا يختفي ولا شيء وتصغر وتكبر دون اختفاء») ═══
   المكتبة تفرغ لوحة GL عند كل تغيير مقاس وتعيد الرسم في إطار rAF التالي،
   لكن سياق WebGL نفسه قد يسقط عند إعادة بناء سطح العرض (تكبير/استعادة
   النافذة في QtWebEngine) — والمكتبة لا تستمع لحدث السقوط إطلاقًا فيموت
   الرسم للأبد. الحل من الصفحة فقط (المكتبة ومسار الشموع كما هما):
   1) webglcontextlost → preventDefault + قلب فوري لمسار Canvas-2D
      الاحتياطي المدمج في المكتبة نفسها (backend=null يحوّل كل أوامر
      الرسم إلى الكانفاس الثنائي) — الشموع تبقى مرئية أثناء موت GL.
   2) webglcontextrestored → إعادة بناء برامج/مخازن/أنسجة GL ثم العودة
      لمسار GL والرسم الكامل.
   3) شبكة أمان كل 2 ثانية: سياق ميت بلا عودة، أو نبض رسم متوقف مع شموع
      على الشاشة → إعادة رسم قسرية — لا حالة فارغة عالقة أبدًا. */
function __badiRepaint(ch) {
  try {
    if (ch._sceneVersion !== undefined) ch._sceneVersion++;
    try { ch.updateLayout && ch.updateLayout(); } catch (e) {}
    try { ch.invalidateTimeMarks && ch.invalidateTimeMarks(); } catch (e) {}
    try { ch.autoScale && ch.autoScale(); } catch (e) {}
    try { ch.invalidate && ch.invalidate(); } catch (e) {}
    try { ch.render && ch.render(performance.now()); } catch (e) {}
  } catch (e) {}
}
function __badiGLTo2D(p) {
  try {
    const ch = p.chart, be = ch._glBackend;
    if (be && be.glCanvas) { try { be.glCanvas.style.display = "none"; } catch (e) {} }
    ch._glBackend = null;
    if (ch.ctx) {
      ch.ctx.backend = null;
      try { ch.ctx.__isGL = false; } catch (e) {}
      try { ch.ctx.setTransform(ch.dpr || 1, 0, 0, ch.dpr || 1, 0, 0); } catch (e) {}
    }
    __badiRepaint(ch);
  } catch (e) {}
}
function __badiGLRestore(p, be) {
  try {
    const ch = p.chart;
    try {
      be._programs = {};
      be._quadVBO = null; be._solidVBO = null; be._instVBO = null;
      try { be._texCache.forEach(function (en) { try { be.gl.deleteTexture(en.tex); } catch (e) {} }); } catch (e) {}
      be._texCache.clear();
      try { be._solid.used = 0; } catch (e) {}
      try { be._inst.used = 0; } catch (e) {}
      try { be._ops.length = 0; } catch (e) {}
      be._initGL();
      be.ready = !!(be._programs && be._programs.solid && be._programs.inst && be._programs.tex);
    } catch (e) { be.ready = false; }
    if (!be.ready) return;
    try { be.glCanvas.style.display = ""; } catch (e) {}
    try { be.resize(ch.W || 300, ch.H || 150, ch.dpr || 1); } catch (e) {}
    try { be.syncPosition(p.cv); } catch (e) {}
    ch._glBackend = be;
    if (ch.ctx) {
      ch.ctx.backend = be;
      try { ch.ctx.__isGL = true; } catch (e) {}
      try { ch.ctx.setTransform(ch.dpr || 1, 0, 0, ch.dpr || 1, 0, 0); } catch (e) {}
    }
    __badiRepaint(ch);
  } catch (e) {}
}
function __badiArmGL(p) {
  try {
    const ch = p && p.chart, cv = p && p.cv;
    const be = ch && ch._glBackend;
    if (!ch || !cv || !be || !be.glCanvas || be.__badiArmed) return;
    be.__badiArmed = true;
    be.__badiDeadAt = 0;
    be.glCanvas.addEventListener("webglcontextlost", function (e) {
      try { e.preventDefault(); } catch (_) {}
      be.__badiDeadAt = performance.now();
      try { be.ready = false; } catch (_) {}
      __badiGLTo2D(p);            /* الشموع مرئية فورًا على المسار الاحتياطي */
    }, false);
    be.glCanvas.addEventListener("webglcontextrestored", function () {
      be.__badiDeadAt = 0;
      __badiGLRestore(p, be);     /* إعادة بناء GL كاملة والعودة له */
    }, false);
  } catch (e) {}
}
setInterval(function () {
  try {
    (typeof panes !== "undefined" && panes.forEach ? panes : []).forEach(function (p) {
      try {
        if (!p || !p.chart || !p.cv) return;
        const ch = p.chart, be = ch._glBackend;
        if (be && be.gl) {
          if (!be.__badiDeadAt && be.gl.isContextLost && be.gl.isContextLost()) {
            be.__badiDeadAt = performance.now();
            __badiGLTo2D(p);      /* سقوط بلا حدث — نفس العلاج الفوري */
          } else if (be.__badiDeadAt && performance.now() - be.__badiDeadAt > 5000) {
            be.__badiDeadAt = 0;  /* لا عودة قادمة — 2D يبقى (مرئي دائمًا) */
          }
        }
        const last = (typeof ch._lastRenderTime === "number") ? ch._lastRenderTime : 0;
        const hasData = !!(p.dataArr && p.dataArr.length);
        if (hasData && last && performance.now() - last > 15000 &&
            p.cv.clientWidth > 50 && p.cv.clientHeight > 50) {
          __badiRepaint(ch);      /* نبض رسم متوقف مع شموع — إعادة رسم قسرية */
        }
      } catch (e) {}
    });
  } catch (e) {}
}, 2000);
/* ═══ v3.0.84: ستارة التجميد الصحيحة — تكبير/تصغير بلا أي اختفاء (أمر المالك
   الثلاثي: «يجب ان لا يختفي ولا شيء وتصغر وتكبر دون اختفاء») ═══
   سبب الفراغ المرئي في التطبيق: المكتبة تفرغ الكانفاس عند كل تغيير مقاس
   (canvas.width = …) وتعيد الرسم في إطار rAF التالي، لكن QtWebEngine أثناء
   تكبير/استعادة النافذة قد يوقف rAF لحظات أثناء إعادة بناء سطح العرض فيرى
   المالك فراغًا بين التفريغ وعودة الرسم. طبقات v3.0.83 تعالج الموت الدائم
   لكنها لا تضمن صفر إطار فارغ. العلاج النهائي — لقطة حية مُثبتة بنمط زر
   الكاميرا المُثبت نفسه (render ثم قراءة بنفس المهمة فتُقرأ طبقة GL حتى بلا
   preserveDrawingBuffer) + تحقق بكسلي حقيقي + ذوبان مشروط بإطار جديد موثق. */
function __badiVeilVerify(src) {
  try {
    if (!src || !src.width || !src.height) return false;
    var w = 32, h = 24;
    var off = __badiVeilVerify._c || (__badiVeilVerify._c = document.createElement("canvas"));
    off.width = w; off.height = h;
    var cx = off.getContext("2d", { willReadFrequently: true });
    if (!cx) return false;
    cx.clearRect(0, 0, w, h);
    cx.drawImage(src, 0, 0, w, h);
    var d = cx.getImageData(0, 0, w, h).data;
    var on = 0;
    for (var i = 3; i < d.length; i += 4) { if (d[i] > 16) on++; }
    return on >= 6;                       /* فارغ حقيقي = صفر، رسم حقيقي = عشرات */
  } catch (e) { return false; }
}
function __badiVeilOf(p) {
  try {
    if (p.__badiVeil) return p.__badiVeil;
    var host = p.cv && p.cv.parentElement;
    if (!host) return null;
    var v = document.createElement("canvas");
    v.className = "__badiVeil";
    var st = v.style;
    st.position = "absolute";
    st.pointerEvents = "none";
    st.zIndex = "30";
    st.display = "none";
    st.opacity = "1";
    st.transition = "none";
    host.appendChild(v);
    p.__badiVeil = v;
    return v;
  } catch (e) { return null; }
}
function __badiVeilCapture(p) {
  try {
    var ch = p.chart;
    var glc = (ch && ch._glBackend && ch._glBackend.glCanvas) || null;
    var W = p.cv.width, H = p.cv.height;
    if (!W || !H) return;
    if (!p.__badiScratch || p.__badiScratch.width !== W || p.__badiScratch.height !== H) {
      p.__badiScratch = document.createElement("canvas");
      p.__badiScratch.width = W; p.__badiScratch.height = H;
    }
    var cx = p.__badiScratch.getContext("2d");
    if (!cx) return;
    cx.clearRect(0, 0, W, H);
    if (glc) { try { cx.drawImage(glc, 0, 0, W, H); } catch (e) {} }
    cx.drawImage(p.cv, 0, 0, W, H);
    /* اللقطة الفارغة (كل ألفا = صفر) لا تُصبح «آخر صورة صالحة» أبدًا */
    if (__badiVeilVerify(p.__badiScratch)) {
      if (!p.__badiLastGood || p.__badiLastGood.width !== W || p.__badiLastGood.height !== H) {
        p.__badiLastGood = document.createElement("canvas");
        p.__badiLastGood.width = W; p.__badiLastGood.height = H;
      }
      p.__badiLastGood.getContext("2d").drawImage(p.__badiScratch, 0, 0);
      p.__badiLastGoodAt = performance.now();
    }
  } catch (e) {}
}
function __badiVeilArm(p) {
  try {
    var ch = p && p.chart;
    if (!ch || ch.__badiVeilArmed) return;
    ch.__badiVeilArmed = true;
    var orig = ch.render;
    ch.render = function (t) {
      var r = orig.call(ch, t == null ? performance.now() : t);
      /* التقاط فوري أثناء انفجار التكبير/التصغير، وإلا مرة كل 400ms فقط */
      var now = performance.now();
      if ((window.__badiLastResizeAt && now - window.__badiLastResizeAt < 300) ||
          !p.__badiCapAt || now - p.__badiCapAt >= 400) {
        p.__badiCapAt = now;
        __badiVeilCapture(p);
      }
      return r;
    };
  } catch (e) {}
}
function __badiVeilPin(p) {
  try {
    var src = p.__badiLastGood;
    if (!src || !p.cv) return;
    var r = p.cv.getBoundingClientRect();
    if (!r || r.width < 2 || r.height < 2) return;
    var host = p.cv.parentElement;
    var hr = host.getBoundingClientRect();
    var v = __badiVeilOf(p);
    if (!v) return;
    var dpr = (p.chart && p.chart.dpr) || 1;
    var bw = Math.max(1, Math.round(r.width * dpr));
    var bh = Math.max(1, Math.round(r.height * dpr));
    if (v.width !== bw) v.width = bw;
    if (v.height !== bh) v.height = bh;
    var cx = v.getContext("2d");
    cx.imageSmoothingEnabled = true;
    cx.imageSmoothingQuality = "high";
    cx.clearRect(0, 0, bw, bh);
    cx.drawImage(src, 0, 0, bw, bh);
    var st = v.style;
    st.transition = "none";               /* التثبيت بلا انتقال — لا نبض أثناء السحب */
    st.display = "block";
    st.top = (r.top - hr.top) + "px";
    st.left = (r.left - hr.left) + "px";
    st.width = r.width + "px";
    st.height = r.height + "px";
    st.opacity = "1";
    p.__badiVeilOn = true;
    p.__badiVeilStart = performance.now();
  } catch (e) {}
}
function __badiVeilMaybeFade(p) {
  try {
    if (!p.__badiVeilOn) return;
    var now = performance.now();
    var quiet = !window.__badiLastResizeAt || (now - window.__badiLastResizeAt >= 180);
    if (!quiet) return;
    /* إطار موثق بعد التثبيت؟ إن لم يوجد (rAF متوقف أثناء إعادة بناء سطح العرض
       — تمامًا السيناريو الذي ندافع ضده) ندفع رسمًا متزامنًا بأنفسنا: نمط زر
       الكاميرا لا يعتمد على rAF أبدًا، فالذوبان حتمي لا يتوقف على حلقة المكتبة */
    if (!(p.__badiLastGoodAt > (p.__badiVeilStart || 0))) {
      if (!p.__badiFadeKick || now - p.__badiFadeKick > 250) {
        p.__badiFadeKick = now;
        try { if (p.chart && p.chart.render) p.chart.render(now); } catch (e) {}
        __badiVeilCapture(p);
      }
      if (!(p.__badiLastGoodAt > (p.__badiVeilStart || 0)) &&
          now - (p.__badiVeilStart || 0) <= 4000) return;   /* ننتظر الدورة التالية */
    }
    var v = p.__badiVeil;
    p.__badiVeilOn = false;
    if (!v) return;
    v.style.transition = "opacity 150ms ease-out";
    v.style.opacity = "0";
    setTimeout(function () {
      try { if (!p.__badiVeilOn) v.style.display = "none"; } catch (e) {}
    }, 180);
  } catch (e) { p.__badiVeilOn = false; }
}
/* استقصاء الذوبان 120ms — يذيب الستارة لحظة توفر إطار حقيقي موثق بعد الاستقرار */
setInterval(function () {
  try {
    (typeof panes !== "undefined" && panes.forEach ? panes : []).forEach(function (p) {
      try { __badiVeilMaybeFade(p); } catch (e) {}
    });
  } catch (e) {}
}, 120);
/* مراقب كثافة البكسل (DPR): تكبير الصفحة/تبديل شاشة بمقياس مختلف يغيّر DPR
   ويفرّغ الكانفاسات بلا حدث resize إطلاقًا — نفس العلاج الكامل يُطلق فورًا */
try {
  var __badiArmDprWatch = function () {
    try {
      var mq = window.matchMedia("(resolution: " + (window.devicePixelRatio || 1) + "dppx)");
      var fn = function () {
        try { window.dispatchEvent(new Event("resize")); } catch (e) {}
        __badiArmDprWatch();
      };
      if (mq.addEventListener) mq.addEventListener("change", fn);
      else if (mq.addListener) mq.addListener(fn);
    } catch (e) {}
  };
  __badiArmDprWatch();
} catch (e) {}
function addPane() {
  const i = panes.length;
  const used = panes.map((p) => p.asset);
  const pool = addedNames().filter((n) => used.indexOf(n) < 0);
  const name = pool.length ? pool[i % pool.length] : (addedNames()[0] || (BOARD[0] && BOARD[0].name) || "BTC/USDT");
  const el = document.createElement("div");
  el.className = "pane";
  el.dataset.pane = i;
  /* v3.0.8 (أمر المالك): جملة «Open this chart — click to select it» أُزالة */
  /* Currency-name bar above the chart finally removed — the same info sits in the OHLC line below (user request) */
  el.innerHTML = '<div class="pane-cv"><canvas></canvas></div>';
  /* v3.0.8 (أمر المالك): طبقة «لا شموع» (الأيقونة + الجملة) أُزالة نهائيًا —
     الطبقة الوحيدة فوق الشارت هي طبقة التحميل السوداء (__badiLoadSpin) */
  $("gridHost").appendChild(el);
  const cv = el.querySelector("canvas");
  const cfg = assetCfg(name);
  const chart = new window.BadiCharts(cv, {
    symbol: { label: cfg.label, priceScale: 100, decimals: cfg.decimals },
    timeframe: { label: "1m", ms: tfMs("1m") },
    theme: window.__BADI_CHART_THEME__ || { drawing: "#38bdf8", drawingActive: "#7dd3fc" },
    /* The native library countdown next to the live candle (owner request): the library's counter
       runs exactly as shipped with its own defaults — the page passes only the on/off state from Settings */
    countdown: { enabled: !!(window.__BADI_UI__ && window.__BADI_UI__.cd) },
    /* v3.0.36 (owner command): candle times render in the user's LOCAL timezone (axis
       marks + crosshair label). Data stays Unix seconds — display-only conversion. */
    timezone: __BADI_LOCAL_TZ,
    hour12: false,
    /* v3.0.51: نوع الشموع المختار (زر «نوع الشموع» جنب بوت تلجرام) — كل لوحة
       جديدة تولد بنوع الشموع الحالي المحفوظ */
    chartType: CT_TYPE
  });
  /* WebGL renderer (owner request — v2.19.2 chart-webgl.js): the WebGL edition creates its GL
     backend automatically inside the constructor — no init call exists or is needed (the old
     v2.19.0 add-on API chart.initWebGL() is gone; the backend shows as the internal property
     _glBackend). GPU path for background/grid/candles/volume when a WebGL context is available,
     and a silent identical Canvas 2D fallback when it is not (no-GPU machines, VMs, software
     mode) — the library's own contract. */
  try { console.log("PAGEDBG webgl=" + !!chart._glBackend); } catch (e) { }
  /* Keep the canvas CSS-driven (root cause of the white strip right of the axis):
     the library's v2.16.0 pin path misreads a CSS-sized canvas — getComputedStyle
     returns px, so it treats width:100% as "not CSS-sized" and pins
     canvas.style.width to the FIRST measured pixel width. Maximizing the window
     afterwards leaves the canvas frozen at the old size and a white strip appears
     right of the price axis (owner report). Restoring the inline 100% keeps the
     pin path from ever running again, the canvas always follows its container,
     and the library's own ResizeObserver keeps chart.W in sync. */
  cv.style.width = "100%";
  cv.style.height = "100%";
  try { window.dispatchEvent(new Event("resize")); } catch (e) {}
  const p = { el: el, head: el.querySelector(".pane-head"), cv: cv, chart: chart, asset: name, tf: "1m", dataArr: [], tick: 0 };
  /* Go-to-live-edge arrow (user request): hidden while the chart hugs the live candle,
     shown as soon as the view is panned/zoomed away from it — one click snaps back */
  const gl = document.createElement("button");
  gl.className = "golive";
  gl.hidden = true;
  gl.title = "Back to the live edge";
  gl.setAttribute("data-golive", "");
  gl.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 12h12"/><path d="M10 7l5 5-5 5"/><path d="M19 5v14"/></svg>';
  el.querySelector(".pane-cv").appendChild(gl);
  p.gl = gl;
  setupChart(chart, p);
  chart.start();
  __badiArmGL(p);   /* v3.0.83: حارس سياق WebGL — لا اختفاء عند التكبير/التصغير */
  __badiVeilArm(p);   /* v3.0.84: ستارة التجميد — التقاط آخر إطار صالح بعد كل رسم */
  __badiFixCountdown(chart);   /* v3.0.6: العداد يبدأ من 60 من لحظة وصول الشمعة — مثل المنصات */
  /* قرار المالك الحرفي («انزع الشموع الوهمية»): في التطبيق (embedded) الوضع يبدأ فارغًا —
     الشموع الحقيقية فقط من سرفر الشموع؛ النسخة الويب المستقلة تحتفظ بمحاكاها القديمة */
  p.dataArr = window.__BADI_EMBEDDED ? [] : generateCandles(cfg, p.tf, 620);
  chart.setData(p.dataArr);
  renderPaneHead(i);
  panes.push(p);
  gl.addEventListener("click", function () { paneGoLive(p); });
  return p;
}

/* ═══ Go-to-live-edge (user request) ═══
   The library pans/zooms freely — the empty space on the right of the candles is the "future"
   area, and after a pan/zoom the last candle stays fixed at that distance from the axis, so the
   gap never closes by itself. paneGoLive() snaps the view back to the newest candle while keeping
   the zoom level untouched: it prefers the library's own goToRealtime() when the owner ships one,
   otherwise it restores the default right offset through the chart's own helpers. */
function paneGoLive(p) {
  try {
    const ch = p && p.chart;
    if (!ch) return;
    if (typeof ch.goToRealtime === "function") { ch.goToRealtime(); return; }
    ch.rightOffset = 4;
    if (typeof ch.constrainRightOffset === "function") ch.constrainRightOffset();
    if (typeof ch.invalidateTimeMarks === "function") ch.invalidateTimeMarks();
    if (typeof ch.autoScale === "function") ch.autoScale();
    if (typeof ch.invalidate === "function") ch.invalidate();
  } catch (e) {}
}
/* The arrow is visible only when the chart is actually away from the live edge
   (default position = 4 bars from the right; more than 3 bars of drift shows it —
   this covers both panning into the past and the empty future space) */
setInterval(function () {
  try {
    (typeof panes !== "undefined" && panes.forEach ? panes : []).forEach(function (p) {
      try {
        if (!p || !p.gl || !p.chart) return;
        const ro = (typeof p.chart.rightOffset === "number") ? p.chart.rightOffset : 0;
        const away = Math.abs(ro - 4) > 3;
        if (p.gl.hidden === away) p.gl.hidden = !away;
      } catch (e) {}
    });
  } catch (e) {}
}, 500);

/** Select a pane — it gets the light border and becomes the editor's target */
function setPaneActive(i) {
  if (!panes[i]) return;
  activePane = i;
  renderPaneActive();
  const ch = aChart();
  if (ch) {
    try { ch.setTool(tool); } catch (e) {}
  }
  window.__BADI_CHART = ch;
  renderTf();
  const p = panes[i];
  if (window.__BADI_EMBEDDED && p.asset !== CUR_ASSET) pickAsset(p.asset);
}

/** Give a pane another asset + timeframe (the engine-fed pane waits for Python data) */
function setPaneAsset(i, name, tfKey) {
  const p = panes[i];
  if (!p) return;
  p.asset = name;
  if (tfKey) p.tf = tfKey;
  const cfg = assetCfg(name);
  try {
    p.chart.setSymbol({ label: cfg.label, priceScale: 100, decimals: cfg.decimals });
    p.chart.setTimeframe({ label: p.tf, ms: tfMs(p.tf) });
  } catch (e) {}
  if (!(window.__BADI_EMBEDDED && i === primaryPane)) {
    /* قرار المالك: في التطبيق لا شموع وهمية — أي لوحة غير أساسية تبدأ فارغة أيضًا */
    p.dataArr = window.__BADI_EMBEDDED ? [] : generateCandles(cfg, p.tf, 620);
    try { p.chart.setData(p.dataArr); } catch (e) {}
    p.tick = 0;
  }
  renderPaneHead(i);
  renderTf();
}

/* ═══ v3.0.89 (أمر المالك: «عندما نطفاه ونعيد تشغيله يجب ان تكون قائمة المؤشرات
   موجودة لا نريدها ان تحذف قائمة المؤشرات من على الشارت بل يجب ان يكونو منطفئين
   فقط») — قائمة المؤشرات التي على الشارت تنجو من إعادة تشغيل التطبيق: كل مؤشر
   كان على الشارت الجلسة الماضية (onChart) يعود عند الإقلاع مرصودًا في القائمة
   لكنه منطفئ — مُسجَّل على الشارت ومخفي (visible=false): يظهر خافتًا في قائمة
   المؤشرات أعلى الشارت، بلا حساب ولا رسم ولا إشارات، ولا يعمل إلا بضغطة ▶ من
   المستخدم نفسه (قاعدة الإقلاع النظيف v3.0.83 باقية كما هي). ═══ */
function restoreChartList() {
  try {
    const ch = aChart();
    if (!ch) return;
    let n = 0;
    for (const f of files) {
      if (!f || f.onChart !== true || f.enabled) continue;
      if (ch.activeIndicators && ch.activeIndicators.has(f.id)) continue;
      if (f.kind === "indicator") {
        const r = compileScript(f.code || "", function () {});
        if (!r || r.error || !r.def) continue;          /* كود غير صالح — لا يُدرج حتى يُصلَّح */
        if (typeof r.def.render !== "function" && typeof r.def.calculate === "function")
          r.def.render = defaultLineRender;
        ch.addIndicator(guardDef(f, r.def), { onEdit: function () { openFile(f.id); } });
      } else if (f.kind === "py") {
        /* محرك بايثون غير مشغّل بعد — التسجيل يرسم لا شيء (القيم فارغة) حتى يُشغَّل بـ ▶ */
        const pm = /^\s*TYPE\s*=\s*["']pane["']/m.exec(f.code || "");
        pyRegister(f.id, { type: pm ? "pane" : "overlay" }, f.fileName);
      } else {
        continue;                                        /* الأدوات والمشفّر .badi يُدارَن من مكانَيهما */
      }
      ch.setIndicatorVisible(f.id, false);
      if (window.__badiNotifyIndVis) { try { window.__badiNotifyIndVis(ch, f.id); } catch (e) {} }
      n++;
    }
    if (n) log("info", "Chart indicator list restored — " + n + " indicator(s) listed but off (exactly as you left them)");
  } catch (e) {}
}

function initPanes() {
  const startName = CUR_ASSET || (addedNames()[0] || (BOARD[0] && BOARD[0].name) || "BTC/USDT");
  /* One chart only — chart splitting fully removed by user request */
  while (panes.length < 1) addPane();
  while (panes.length > 1) {
    const p = panes.pop();
    try { if (p.chart && p.chart.rafId) cancelAnimationFrame(p.chart.rafId); } catch (e) {}
    p.el.remove();
  }
  $("gridHost").dataset.n = "1";
  setPaneAsset(0, startName);
  primaryPane = 0;
  activePane = 0;
  renderPaneActive();
  libReady = true;
  $("libLoading").hidden = true;
  window.__BADI_CHART = aChart();
  /* v3.0.83 (أمر المالك: «لا نجد ولا مؤشر شغال مهما كان»): الإقلاع يبدأ
     نظيفًا دائمًا — لا سلّم تركيب ولا استعادة حالة قديمة؛ المؤشر يعمل
     فقط بضغطة ▶ من المستخدم نفسه خلال الجلسة.
     v3.0.89: نظيف يعني لا شيء يعمل — لا أن القائمة تُحذف: المؤشرات التي كانت
     على الشارت تعود مرصودة ومنطفئة (restoreChartList أعلاه). */
  restoreChartList();
}
let libReady = false;

/* ── Hooks used by the desktop bridge (BRIDGE_POST) ── */
window.__badiPaneState = function () { return { active: activePane, primary: primaryPane, n: panes.length }; };
/* Returns the engine panel itself (not a copy) — so dataArr is really written into the panel on setCandles */
window.__badiPrimary = function () {
  return panes[primaryPane] || panes[0] || null;
};
window.__badiPCH = pChart;
window.__badiShotCanvas = function () { const p = aPane() || panes[0]; return p ? p.cv : null; };
/* setMarket from the Python engine: marks the engine-fed panel and updates its name, timeframe and slices */
window.__badiSetMarket = function (m) {
  try {
    CUR_ASSET = String(m.label || CUR_ASSET);
    let i = paneIdxByAsset(CUR_ASSET);
    if (i < 0) i = 0;
    primaryPane = i;
    const p = panes[i];
    if (p) {
      p.asset = CUR_ASSET;   /* v3.0.45: هوية اللوحة تتبع العملة في التبديل عبر الجسر أيضًا (كما setPaneAsset) */
      p.tf = String(m.tf || p.tf);
      try {
        p.chart.setSymbol({ label: CUR_ASSET, priceScale: 100, decimals: Number(m.dec || assetCfg(CUR_ASSET).decimals) });
        p.chart.setTimeframe({ label: p.tf, ms: Number(m.tfMs || tfMs(p.tf)) });
      } catch (e) {}
      renderPaneHead(i);
      document.querySelectorAll(".tf").forEach((b) => b.classList.toggle("on", b.dataset.tf === p.tf));
    }
    renderPaneActive();
    renderAssets();
  } catch (e) {}
};
/* Trading and balance section removed (user request) — only the signals log remains */

function onRemoved(id) {
  const f = files.find((x) => x.id === id && x.kind === "indicator");
  /* v3.0.89: الحذف من أيقونة السلة على الشارت يُخرجه من قائمة القائمة أيضًا —
     الإطفاء يُبقيه، الحذف يزيله: هذا هو الفرق بين الاثنين */
  if (f) { f.enabled = false; f.onChart = false; scheduleSave(); renderTabs(); renderRunBtn(); }
}

/** Local simulation feed for the non-engine panes + countdowns refresh */
function liveTick() {
  if (live) {
    const nowSec = Math.floor(Date.now() / 1000);
    for (let i = 0; i < panes.length; i++) {
      /* قرار المالك الحرفي: في التطبيق لا محاكاة شموع على أي لوحة — المحرك الحقيقي يقود كل شيء */
      if (window.__BADI_EMBEDDED) break;
      if (window.__BADI_EMBEDDED && i === primaryPane) continue;   // Python drives that pane
      const p = panes[i];
      const cfg = assetCfg(p.asset);
      p.tick++;
      const last = p.dataArr[p.dataArr.length - 1];
      if (!last) continue;
      /* New candle only when the timeframe boundary passes in real time — candles used to be created by
         tick count since boot, drifting candle times off minute boundaries and sticking the countdown at 00 */
      const tf = Math.max(5, Math.floor(tfMs(p.tf) / 1000));
      const lastT = Math.floor(last.time > 1e11 ? last.time / 1000 : last.time);
      const boundary = nowSec - (nowSec % tf);
      if (lastT < boundary) {
        /* Fill the gap if a tick arrived late (sleep/suspend) — capped at 500 candles */
        const gap = Math.min(Math.floor((boundary - lastT) / tf), 500);
        for (let k = 0; k < gap; k++) {
          const nc = newCandleFrom(p.dataArr[p.dataArr.length - 1], tfMs(p.tf), cfg.vol);
          p.dataArr.push(nc);
          p.chart.update(nc);
        }
      } else {
        const sc = stepCandle(last, cfg.vol);
        p.dataArr[p.dataArr.length - 1] = sc;
        p.chart.update(sc);
      }
    }
  }
  sigLocalResolve();
  sigExpireSweep();
}

/* ═══ Signal card ends with the timeframe candle (user request) ═══
   The running card disappears from the signals list as soon as its duration ends —
   and when the engine result arrives the finished card is RECORDED in the saved
   History tab (owner order v3.0.49: the signals log is persisted there). */
function sigExpireSweep() {
  let changed = false;
  const now = Date.now();
  for (const g of SIGS) {
    if (!g.result && !g.expired && g.durSec > 0 && now - g.at >= g.durSec * 1000) { g.expired = true; changed = true; }
  }
  if (changed) renderSignals();
}

/* ═══ Countdown next to the live candle (user request) ═══
   The native countdown of the BADI-CHARTS v2.38.2 library is used as-is: the owner built the counter
   into the library itself (real Unix time, adaptive format, drawn beside the live candle with the
   library's own coordinates). The page keeps no replacement and applies no overrides — Settings only
   toggles it through the official setCountdown API. */
function showLibError(msg) {
  const box = $("libLoading");
  box.hidden = false;
  box.innerHTML = '<div class="liberr"><p>' + esc(msg) + '</p><button class="abtn retry" onclick="location.reload()">Retry</button></div>';
}

/* ═══════════ Init & events ═══════════ */
function buildStatic() {
  $("tfGroup").innerHTML = TF_KEYS.map((k) => '<button class="tf" data-tf="' + k + '">' + k + "</button>").join("");
  /* Frame-list hide/show arrow (user request) — state persisted across sessions */
  const tfAr = $("tfArrow");
  if (tfAr) {
    tfAr.innerHTML = icon("chevron-up", 12);
    tfAr.title = window.__BADI_LANG__ === "ar" ? "إخفاء/إظهار قائمة الفريمات" : "Hide/show the timeframes";
    tfAr.addEventListener("click", function () {
      tfCollapsed = !tfCollapsed;
      try { localStorage.setItem("badiTfCollapsed", tfCollapsed ? "1" : "0"); } catch (e) {}
      applyTfCollapse();
    });
  }
  try { tfCollapsed = localStorage.getItem("badiTfCollapsed") === "1"; } catch (e) { tfCollapsed = false; }
  applyTfCollapse();
  $("edNewBtn").innerHTML = icon("plus", 16);
  $("edCloseBtn").innerHTML = icon("x", 14);
  $("indBtn").innerHTML = icon("arrowsUpDown", 15) + '<span class="btxt">Indicators</span>';
  $("edToggle").innerHTML = icon("code", 15) + '<span class="btxt">Editor</span>';
  /* Open-app-folder button — next to the editor button (user request) */
  const dbIco = $("dirBtn");
  if (dbIco) dbIco.innerHTML = icon("folder", 15) + '<span class="btxt">Folder</span>';
  /* BADI icons: encrypt indicator (lock) + import encrypted indicator (download) */
  const beIco = $("badiEnc"), biIco = $("badiImp"), bieIco = $("badiImpEmpty");
  if (beIco) beIco.innerHTML = icon("lock", 13);
  if (biIco) biIco.innerHTML = icon("dl", 13);
  if (bieIco) bieIco.innerHTML = icon("dl", 13);
  $("webTg").innerHTML = icon("send", 14) + '<span class="btxt">Bot Telegram</span>';
  /* v3.0.38: زر تنزيل الشموع جنب زر بوت تلجرام + بطاقة الخيارات الثلاثة */
  const dlBtn = $("dlCandles");
  if (dlBtn) dlBtn.innerHTML = icon("dl", 14) + '<span class="btxt">Candles</span>';
  /* v3.0.51: زر «نوع الشموع» جنب زر بوت تلجرام — بطاقة بكل أنواع الشموع */
  const ctB = $("ctBtn");
  if (ctB) ctB.innerHTML = icon("candle", 14) + '<span class="btxt">Candle Type</span>';
  const ctX = $("ctClose");
  if (ctX) ctX.innerHTML = icon("x", 14);
  /* v3.0.39: زر «أدواتي» جنب زر بوت تلجرام + زر شريط المحرر (الأداة فقط) —
     العناوين والنصوص bilingual تُضبط في refreshMyToolsStatic()/renderEdBar() */
  /* v3.0.40 (أمر المالك): «بخصوص ايقونة اداوات الرسم ضع ايقونة القلم» — أيقونة
     زر «أدواتي» صارت القلم بدل المفتاح الإنجليزي، ومنطقية: القلم نفسه يُستخدم
     لأداة الرسم في معالج الإنشاء (optTool) وتبويبات الملفات */
  const mtBtn = $("myToolsBtn");
  if (mtBtn) mtBtn.innerHTML = icon("pen", 14) + '<span class="btxt">My Tools</span>';
  /* v3.0.40 (أمر المالك): «وبطاقتها ضع فيها ايضا علامة اكس لغلقها» — زر × لإغلاق
     بطاقة «أدواتي» مثل × بطاقة معالج الإنشاء (wz-x)، ويُضبط نصه في renderMyToolsMenu */
  const mtXBtn = $("mtClose");
  if (mtXBtn) mtXBtn.innerHTML = icon("x", 14);
  /* v3.0.53 (أمر المالك): «ضف علامة اكس في بطاقة زر تنزيل الشموع الى المجلد» —
     أيقونة × رأس بطاقة تنزيل الشموع، بنفس أيقونة بطاقتَي نوع الشموع وأدواتي */
  const dlXBtn = $("dlClose");
  if (dlXBtn) dlXBtn.innerHTML = icon("x", 14);
  const etlBtn = $("edToolList");
  if (etlBtn) etlBtn.innerHTML = icon("plus", 13) + '<span class="btxt">Add to my tools</span>';
  const dlJ = $("dlJson"), dlT = $("dlTxt"), dlC = $("dlCsv");
  if (dlJ) dlJ.innerHTML = '<span class="oicon">' + icon("code", 26) + '</span><b>JSON</b><small>data for indicators and programs — time = Unix seconds</small>';
  if (dlT) dlT.innerHTML = '<span class="oicon">' + icon("type", 26) + '</span><b>TXT</b><small>readable table — datetime in LOCAL time</small>';
  if (dlC) dlC.innerHTML = '<span class="oicon">' + icon("grid", 26) + '</span><b>CSV</b><small>Excel / spreadsheets — time + datetime columns</small>';
  /* Hide buttons inside the card header + show button on the chart toolbar */
  $("sigHide").innerHTML = icon("chevron-left", 14);
  /* Bell + count badge — the badge is re-added with the icon because innerHTML wipes children (user request) */
  $("sigShow").innerHTML = icon("bell", 14) + '<i id="sigBadge" hidden></i>';
  updateSigBadge();
  $("assetAdd").innerHTML = icon("plus", 13);
  $("amX").innerHTML = icon("x", 12);
  $("assetPrev").innerHTML = icon("chevron-left", 13);
  $("assetNext").innerHTML = icon("chevron-right", 13);
  $("amSearchIco").innerHTML = icon("search", 14);
  $("fitBtn").innerHTML = icon("maximize", 14);
  $("sigSound").innerHTML = icon(soundOn ? "volume" : "volumex", 14);
  $("sigClear").innerHTML = icon("trash", 12);
  $("cClear").innerHTML = icon("x", 12);
  $("cHide").innerHTML = icon("chevron-down", 12);
  $("delBtn").innerHTML = icon("trash", 13);
  paintSaveBtnIdle();   /* v3.0.48: نفس الحالة الهدوءية في الإقلاع */
  $("emptyNew").innerHTML = icon("file-plus", 22) + "<span>Create a new file (indicator or drawing tool)</span>";
  $("wzClose").innerHTML = icon("x", 14);
  $("optIndicator").innerHTML = '<span class="oicon">' + icon("candle", 30) + '</span><b>Indicator</b><small id="optIndSub">Calculations drawn over the candles or in a bottom pane — waits for ▶ Run</small>';
  $("optTool").innerHTML = '<span class="oicon">' + icon("pen", 30) + '</span><b>Drawing Tool</b><small>Interactive drag-on-chart tool — activated immediately on creation</small>';
  refreshMyToolsStatic();   /* v3.0.39: عناوين أدواتي بلغة الإقلاع + حالة زر شريط المحرر */
  refreshCtStatic();        /* v3.0.51: عنوان زر «نوع الشموع» بلغة الإقلاع */
}

function loadState() {
  let f = loadFiles();
  if (!f) f = seedExamples();
  /* v3.0.82: كل إقلاع نظيف — لا مؤشر شغّال مهما كان (أمر المالك) */
  f.forEach((x) => { if (x && x.enabled) x.enabled = false; });
  files = f;
  activeId = f.length ? f[0].id : null;
}

let wzStep = 1, wzKind = null, wzLang = "js";
const WZ_TITLES = { 1: "Create New File", 2: "Choose Language", 3: "Name It" };
function setNfLang(l) {
  wzLang = l;
  $("nfLangJs").classList.toggle("on", l === "js");
  $("nfLangPy").classList.toggle("on", l === "py");
}
function wzShow(step) {
  wzStep = step;
  $("wzPane1").hidden = step !== 1;
  $("wzPane2").hidden = step !== 2;
  $("wzPane3").hidden = step !== 3;
  $("wzTitle").textContent = WZ_TITLES[step];
  $("wzBar").style.width = (step * 33.3) + "%";
  const dots = $("wzDots").children;
  for (let i = 0; i < dots.length; i++) dots[i].className = i < step ? "on" : "";
  $("wzBack").hidden = step === 1;
  const nx = $("wzNext");
  nx.textContent = step === 3 ? "Create" : "Continue";
  nx.disabled = step === 1 && !wzKind;
  if (step === 2) {
    const toolNoPy = wzKind === "tool";
    $("nfLangPy").disabled = toolNoPy || !window.__BADI_EMBEDDED;
    $("wzLangNote").hidden = !toolNoPy;
    if (toolNoPy) setNfLang("js");       /* tools are JavaScript-only */
  }
  if (step === 3) {
    $("wzKindLabel").textContent = wzKind === "tool" ? "drawing tool" : "indicator";
    $("nfName").placeholder = wzLang === "py" ? "Python Indicator" : (wzKind === "tool" ? "My Tool" : "My Indicator");
    /* v3.0.39: الخطوة 3 توضح للمالك كيف تُدرج الأداة في قائمة «أدواتي» — الزر الوحيد */
    const arW = window.__BADI_LANG__ === "ar";
    $("wzNote3").textContent = wzKind === "tool"
      ? (arW ? "يفتح الملف في المحرر فورًا وتُفعّل الأداة مباشرة — في شريط المحرر سيظهر زر «إضافة إلى أدواتي»: هو الطريقة الوحيدة لإدراج الأداة في قائمة أدواتي (زر أدواتي جنب بوت تلجرام) — لا إضافة تلقائية أبدًا."
             : "The file opens in the editor right away and the tool activates immediately — the editor bar shows an “Add to my tools” button: the ONLY way the tool enters the MY TOOLS list (the My Tools button next to the Telegram bot). Never automatic.")
      : (arW ? "يفتح الملف في المحرر فورًا — عدّل الكود ثم اضغط ▶ تشغيل لتطبيقه على الشارت."
             : "The file opens in the editor right away — indicators run after ▶ Run, drawing tools activate immediately.");
    try { $("nfName").focus(); $("nfName").select(); } catch (e) {}
  }
}
function wzNext() {
  if (wzStep === 1) { if (wzKind) wzShow(2); return; }
  if (wzStep === 2) { wzShow(3); return; }
  createFile(wzKind === "tool" ? "tool" : (wzLang === "py" ? "py" : "indicator"), $("nfName").value);
}
function openNewModal() {
  wzKind = null;
  setNfLang("js");
  badiSend("rescan", "1");   /* Scan the BadiCharts folder before creating a new file */
  $("optIndicator").classList.remove("on");
  $("optTool").classList.remove("on");
  $("nfName").value = "";
  $("newModal").hidden = false;
  wzShow(1);
}
function closeNewModal() { $("newModal").hidden = true; }
function closeEditor() {
  editorOpen = false;
  renderEdToggle(); applyEdW();
  window.dispatchEvent(new Event("resize"));
}

/* ═════ Currency strip: chips = flag + name + payout + market dot + a SMALL × ON the card
   to remove that currency from the strip (the × back on the card itself — user request) ═════ */
var BOARD = [];
var ADDED = null;          /* embedded mode: the desktop app is the source of truth */
const ASSETS_KEY = "badiAssetsV1";
function buildBoard() {
  const mk = (window.__BADI_BOOT_FILES || {}).market;
  if (mk && Array.isArray(mk.board) && mk.board.length) return mk.board;
  return SYMBOL_KEYS.map((k) => ({ name: SYMBOLS[k].label, payout: 87, flag: "", key: k }));
}
function boardNames() { return BOARD.map((x) => x.name); }
function addedNames() {
  const valid = (list) => boardNames().filter((n) => list.indexOf(n) >= 0);
  if (window.__BADI_EMBEDDED) {
    if (ADDED === null) {
      const mk = (window.__BADI_BOOT_FILES || {}).market;
      let def = (mk && Array.isArray(mk.added) && mk.added.length) ? valid(mk.added) : [];
      /* v3.0.46 (أمر المالك: «ابقي العملة الافتراضية فقط»): بلا قائمة محفوظة
         تُزرع الافتراضية فقط — لا عملات تلقائية بجانبها (EUR/USD لم تعد تُزرع) */
      if (!def.length) {
        def = valid(["USD/DZD OTC"]);
        if (!def.length) def = boardNames().slice(0, 1);
      }
      ADDED = def;
    }
    return ADDED.slice();
  }
  try {
    const r = JSON.parse(localStorage.getItem(ASSETS_KEY) || "null");
    if (Array.isArray(r)) return valid(r.filter((n) => typeof n === "string"));
  } catch (e) { /* corrupted storage */ }
  let def = valid(["USD/DZD OTC"]);      /* v3.0.46: الافتراضية فقط — لا عملات تلقائية */
  if (!def.length) def = boardNames().slice(0, 1);
  try { localStorage.setItem(ASSETS_KEY, JSON.stringify(def)); } catch (e) {}
  return def;
}
function assetsSave(list) {
  if (!list.length) return;                    /* there must always be ONE currency on the bar */
  if (window.__BADI_EMBEDDED) {
    ADDED = boardNames().filter((n) => list.indexOf(n) >= 0);
    /* the desktop app is the source of truth — report and it echoes the new list back */
    badiSend("assets", JSON.stringify(ADDED));
  }
  try { localStorage.setItem(ASSETS_KEY, JSON.stringify(list)); } catch (e) {}
}
function curAssetLabel() { return CUR_ASSET; }
/** Add/remove a currency from the bar (menu row click) — never remove the last one */
function toggleAsset(name) {
  const cur = addedNames();
  if (cur.indexOf(name) >= 0) {
    if (cur.length <= 1) { log("info", "At least one currency must stay on the bar"); return; }
    const rest = cur.filter((n) => n !== name);
    assetsSave(rest);
    /* v3.0.46 (أمر المالك: «عندما نضغط على علامة اكس الزالتها من الشريط يجب ان
       يفتح شارت العملة التي جنبها اوك وليس تبقا واجهة الشارت مجهولة الهوية
       والعملة التي جنبها ايضا ايطارها السود يكون ازرق لكي تدل على انها فتحت»):
       إذا كانت المزالة هي المفتوحة نفسها فلا يبقى الشارت مجهول الهوية — نفتح
       شارت المجاورة في نفس مكانها على الشريط (التالية، وإلا السابقة إذا كانت
       آخر بطاقة) بنفس مسار النقرة تمامًا، فيتحرك CUR_ASSET إليها ويصبح إطار
       بطاقتها أزرق (.on) دلالةً على أنها فُتحت. والعملة المزالة تبقى مفتوحة في
       الخلفية وتبث كما هو عقد v3.0.45 حرفيًا — لمس شارتها لا يوقف بثها. */
    if (curAssetLabel() === name) {
      const slot = cur.indexOf(name);
      const adj = rest[Math.min(slot, rest.length - 1)] || rest[rest.length - 1] || rest[0];
      if (adj) openAssetChart(adj);
    }
  } else {
    assetsSave(cur.concat([name]));
  }
  renderAssets();
  renderAssetMenu();
}
/* Two-flag wrap (base right, quote left — the owner's HTML design) when the board
   item carries flag2; a single flag/icon otherwise — one helper for the 3 render sites.
   v3.0.58: when the BASE currency is USD the stacking flips (.flags-flip) so the
   other flag (DZD/BRL/EGP/…) renders ABOVE the American flag — everywhere. */
function __badiPairFlip(it) {
  try {
    var c = String((it && (it.code || it.name)) || "").trim();
    var m = /\((OTC)\)$/i.exec(c); if (m) c = c.slice(0, m.index);   /* "USD/DZD (OTC)" → "USD/DZD" */
    if (/_otc$/i.test(c)) c = c.slice(0, -4);                        /* raw code "USDDZD_otc" → "USDDZD" */
    c = c.replace(/[\s\/\-_]/g, "").toUpperCase();
    if (/^[A-Z]{6,}$/.test(c)) {
      var base = c.slice(0, 3), quote = c.slice(3, 6);
      if (base === "USD" && quote !== "USD") return true;
    }
  } catch (e) {}
  return false;
}
function aflagWrap(it) {
  if (!it || !it.flag) return "";
  if (it.flag2) return '<span class="flags-wrap' + (__badiPairFlip(it) ? " flags-flip" : "") + '"><img class="flag-img flag-base" src="' + it.flag + '" alt="">'
    + '<img class="flag-img flag-quote" src="' + it.flag2 + '" alt=""></span>';
  return '<img class="aflag" src="' + it.flag + '" alt="">';
}
function renderAssets() {
  const box = $("assetChips");
  if (!box) return;
  const cur = curAssetLabel();
  /* The currency card ends with the small ×: clicking it removes the currency from the strip instantly —
     clicking the rest of the card opens its chart (user request: bring × back onto the card itself) */
  box.innerHTML = addedNames().map((n) => {
    const it = BOARD.filter((x) => x.name === n)[0];
    if (!it) return "";
    const ar = window.__BADI_LANG__ === "ar";
    const open = (typeof badiMarketOpen === "function") ? badiMarketOpen(it.name) : true;
    const stT = ar ? (open ? "السوق مفتوح" : "السوق مغلق") : (open ? "Market open" : "Market closed");
    const delT = ar ? "إزالة " + it.name + " من الشريط" : "Remove " + it.name + " from the strip";
    return '<span class="achip' + (it.name === cur ? " on" : "") + '" data-asset="' + esc(it.name) +
      '" title="' + esc(it.name) + ' — open this chart">'
      + aflagWrap(it)
      + "<b>" + esc(it.name) + "</b>"
      + '<i class="apay">' + Number(it.payout || 0) + "%</i>"
      + '<i class="amdot ' + (open ? "open" : "closed") + '" title="' + stT + '"></i>'
      + '<i class="adel" data-del="' + esc(it.name) + '" title="' + esc(delT) + '">'
      + '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3.4" stroke-linecap="round"><path d="M6 6l12 12M18 6L6 18"/></svg></i></span>';
  }).join("") || '<span class="aempty">No currencies — add them from the + menu</span>';
}
window.__badiRenderAssets = renderAssets;   /* the desktop bridge refreshes it on setMarket */

/* ═══ v3.0.8 (أمر المالك): طبقة «لا شموع» أُزالة نهائيًا («الطبقة السفلية التي
   فيها ايقونة لا توجد شموع وتلك الجملة انزعها ابقي فقط طبقة تحميل») — بقيت
   الاسمَين كدالتين فارغتين لأن الكود يستدعيهما بأمان في كل مكان، والطبقة
   الوحيدة فوق الشارت هي طبقة التحميل السوداء (__badiLoadSpin) ═══ */
window.__badiUpdateEmpty = function () {};
window.__badiRefreshEmpty = function () {};
/** Open a currency's chart: select (or reuse) a pane, then switch the feed to it */
function openAssetChart(name) {
  const it = BOARD.filter((x) => x.name === name)[0];
  /* v3.0.11: الاسم المحفوظ من جلسة سابقة قد لا يكون في اللوحة المحلية عند البارد —
     كانت الضغطة التلقائية تنسحب بصمت فتبقى اللوحة بلا رمز ولا بطاقة زرقاء (صورة
     المالك بلا شموع). الآن نمرر الاسم كما هو: نضبط اللوحة والهوية ونرسل لبايثون
     (يحل الاسم عبر لوحته بالتطابق الطبيعي) — فتُفتح اللوحة من أول لحظة. */
  const nm = it ? it.name : String(name || "");
  if (!nm) return;
  let i = paneIdxByAsset(nm);
  if (i < 0) { i = activePane; setPaneAsset(i, nm); }
  CUR_ASSET = nm;
  setPaneActive(i);
  if (window.__BADI_EMBEDDED) {
    console.log("BADI::dbg boot-open " + nm + (it ? " (board)" : " (saved-name)"));
    badiSend("asset", nm);                  /* the bridge forwards it to Python */
    renderAssets();
  } else {
    symbol = (it && it.key) || symbol;
    renderAssets();
  }
}
const pickAsset = openAssetChart;           /* bridge compat alias */
/* currency list popup (+ button): click a currency row = add it to the bar AND open its chart
   (user request: both together, not add only) — the small tog icon toggles the strip only */
/* ═══ v3.0.27 (أمر المالك): الأقسام الأربعة داخل بطاقة قائمة العملات —
   فوركس · كريبتو · سلع · أسهم. تصنيف محلي خالص من الكود والاسم (بلا شبكة)
   وكل أصل يسقط في قسم واحد حتمًا — غير المصنّف يذهب للفوركس فلا أصل يضيع ═══ */
var AM_CAT = "";                     /* القسم النشط: "" = كل الأصول */
var AM_CATS = [
  { id: "fx",     ar: "فوركس", en: "Forex" },
  { id: "crypto", ar: "كريبتو", en: "Crypto" },
  { id: "comm",   ar: "سلع",    en: "Commodities" },
  { id: "stocks", ar: "أسهم",   en: "Stocks" }
];
/* كريبتو: نفس قواعد كوتكس (_QX_CC: BTC ETH LTC XRP SOL DOT BNB BCH ETC DAS ZEC TON LIN AXS AT AVA TRU)
   + أشهر القائمة — تُفحص أصل العملة بعد تجريد لاحقة OTC وUSDT/USD */
var AM_CRYPTO_RE = /^(BTC|ETH|LTC|XRP|SOL|DOT|BNB|BCH|ETC|DAS|ZEC|TON|LIN|AXS|AT|AVA|TRU|DOGE|ADA|TRX|SHIB|UNI|MATIC|AAVE|XLM|NEO|EOS|ALGO|FIL|ICP|VET|THETA|FTM|SAND|MANA|AVAX|ATOM|DASH|LINK|KSM|COMP|YFI|SNX|MKR|ZRX|BAT|ENJ|ANKR|SUSHI|CAKE|XMR|WAVES|QTUM|LSK|OMG|KNC|ZIL|ONT|IOST|STEEM|XEM|DGB|CRV)(USDT|USDC|USD|EUR|GBP|JPY|BTC|ETH)?$/;
function _amCodeBase(code) {
  return String(code || "").replace(/_OTC$/i, "").toUpperCase();
}
function _amIsCrypto(code, nm) {
  if (AM_CRYPTO_RE.test(_amCodeBase(code))) return true;
  return /(BITCOIN|ETHEREUM|DOGECOIN|LITECOIN|RIPPLE|SOLANA|POLKADOT|CARDANO|CHAINLINK|TONCOIN|TRON\b|SHIBA|AVALANCHE|BINANCE|XRP\b|\bBTC\b|\bETH\b)/.test(nm);
}
/* سلع: المعادن (ذهب/فضة/بلاتين/بلاديوم/نحاس) والطاقة (برنت/WTI/الغاز الطبيعي) */
function _amIsComm(code, nm) {
  var c = _amCodeBase(code);
  if (/^(XAU|XAG|XPT|XPD|XCU)/.test(c)) return true;
  return /(BRENT|CRUDE|WTI|\bOIL\b|NGAS|NATURAL\s+GAS|GASOIL|\bGOLD\b|\bSILVER\b|PLATINUM|PALLADIUM|\bCOPPER\b)/.test(c + " " + nm);
}
/* أسهم: أسهم الشركات (لاحقة كوتكس _stf + الأسماء) ومؤشرات الأسهم (كود أو اسم رقمي) —
   لا قسم مستقل للمؤشرات بقرار المالك: الأقسام أربعة فقط */
function _amIsStock(code, nm) {
  var c = _amCodeBase(code);
  if (/_STF$/.test(c)) return true;
  if (/^(AXJ|CHI|F40|FTS|JPX|HSI|IBX|STX|DEL|SPN|SPX|NDX|DJI|DAX|E50|EU5|USA)/.test(c)) return true;
  if (/\d/.test(c)) return true;                   /* أكواد المؤشرات تحمل أرقامًا (DEU30 · US500 · CHIA50 …) — أزواج العملات لا تحمل أرقامًا أبدًا */
  if (/\d/.test(nm)) return true;                  /* أسماء المؤشرات تحمل أرقامًا (AUS 200 · CAC 40 …) */
  return /(APPLE|TESLA|MICROSOFT|AMAZON|GOOGLE|ALPHABET|META\b|FACEBOOK|NETFLIX|INTEL|MCDONALD|NIKE|PFIZER|COCA.?COLA|VISA\b|MASTERCARD|TWITTER|ALIBABA|BAIDU|BOEING|DISNEY|GOLDMAN|JPMORGAN|WALMART|STARBUCKS|ORACLE|\bIBM\b|VERIZON|PEPSI|CITIGROUP|BANK OF AMERICA|CISCO|NVIDIA|\bAMD\b|QUALCOMM|ABBVIE|MERCK|JOHNSON|CHEVRON|EXXON|FEDEX|AIRBNB|UBER\b|LYFT|SPOTIFY|PAYPAL|SANTANDER|HSBC|TOYOTA|HONDA|FORD\b|BMW|LVMH|AIRBUS|NOKIA|ERICSSON|SIEMENS|ADIDAS|PHILIPS|REPSOL|UNILEVER|NESTLE|ROCHE|NOVARTIS|\bSAP\b|DELL\b)/.test(nm);
}
function amClassOf(it) {
  try {
    var c = String((it && (it.key || it.code)) || "");
    var n = String((it && it.name) || "").toUpperCase();
    if (_amIsCrypto(c, n)) return "crypto";
    if (_amIsComm(c, n)) return "comm";
    if (_amIsStock(c, n)) return "stocks";
  } catch (e) {}
  return "fx";
}
function amCatCounts() {
  var n = { fx: 0, crypto: 0, comm: 0, stocks: 0 };
  (BOARD || []).forEach(function (it) { var k = amClassOf(it); n[k] = (n[k] || 0) + 1; });
  return n;
}
/* شرائح الأقسام فوق العدّاد: الاسم + عدّاد أصوله، والقسم النشط مظلل
   v3.0.29 (أمر المالك): بين الأقسام خطٌّ فاصل صغير (لا إطارات) — <i> بحق am-cat-sep
   وفوقه المستمع على #amCats يستهدف [data-amcat] فلا يلمسه الضغط أبدًا */
function renderAssetCats() {
  var box = $("amCats");
  if (!box) return;
  var ar = window.__BADI_LANG__ === "ar";
  var cnt = amCatCounts();
  box.innerHTML = AM_CATS.map(function (cat) {
    var lbl = ar ? ("قسم " + cat.ar) : (cat.en + " section");
    return '<button class="am-cat' + (AM_CAT === cat.id ? " on" : "") + '" data-amcat="' + cat.id
      + '" title="' + esc(lbl) + '">' + (ar ? cat.ar : cat.en)
      + " <b>" + (cnt[cat.id] || 0) + "</b></button>";
  }).join('<i class="am-cat-sep" aria-hidden="true"></i>');
}
function renderAssetMenu() {
  const box = $("amList");
  if (!box) return;
  const q = (($("amSearch") && $("amSearch").value) || "").trim().toLowerCase();
  /* v3.0.27: القسم النشط يُصفّي الصفوف فوق البحث — "" = كل الأصول */
  const rows = BOARD.filter((it) => (!q || it.name.toLowerCase().indexOf(q) >= 0) && (!AM_CAT || amClassOf(it) === AM_CAT));
  const ar = window.__BADI_LANG__ === "ar";
  renderAssetCats();
  /* v3.0.88 (شكوى المالك: «عندما نضغط على قائمة العملات يتجمد التطبيق لثواني»):
     كل حساب يُنفَّذ مرة واحدة قبل الفرز والرسم — كان فحص الانفتاح يعاد داخل مقارنات
     الفرز (آلاف الاستدعاءات) وقائمة «المضاف» تُعاد لكل صف — والآن: مجموعة المضاف
     وحالة الانفتاح تُحسبان مرة واحدة لكل صف، ثم الرسم نفسه على دفعات صغيرة:
     الدفعة الأولى ترسم في إطار الفتح نفسه فالقائمة تظهر خفيفة فورًا، والبقية
     تُلحق عبر requestAnimationFrame — ورقم توليد يُلغي أي رسم قديم متأخر. */
  const openOf = (it) => (typeof badiMarketOpen === "function") ? badiMarketOpen(it.name) : true;
  const addedSet = new Set(addedNames());
  rows.forEach(function (it) { it._open = openOf(it); it._on = addedSet.has(it.name); });
  /* v3.0.12 (أمر المالك): المغلقة دائمًا آخر القائمة — المفتوحة أولًا (الأعلى
     دفعًا) ثم كل المغلقة في الأسفل — بالمفاتيح المحسوبة مسبقًا نفسها */
  rows.sort((a, b) => {
    if (a._open !== b._open) return b._open ? 1 : -1;
    return (Number(b.payout || 0) - Number(a.payout || 0)) || a.name.localeCompare(b.name);
  });
  /* قرار المالك: كلمة مفتوح ومغلق بجوار القائمة — عدّاد مختصر أعلى قائمة + وشارة على كل صف */
  const stBox = $("amStates");
  if (stBox) {
    const openN = rows.reduce((acc, it) => acc + (it._open ? 1 : 0), 0);
    stBox.innerHTML = '<i class="amstate open">' + (ar ? "مفتوح " : "Open ") + openN + '</i>'
                    + '<i class="amstate closed">' + (ar ? "مغلق " : "Closed ") + (rows.length - openN) + '</i>';
  }
  const rowHtml = (it) => {
    const on = it._on, open = it._open;
    /* Clicking the currency itself in the list = both together: it is added to the strip if not there, then its chart opens (user request).
       The small toggle icon remains for adding/removing the currency from the strip only, without opening the chart. */
    const rowT = ar ? ("افتح شارت " + it.name + " ويُضاف إلى الشريط") : ("Open the " + it.name + " chart and add it to the bar");
    const togT = ar ? (on ? "إزالة " + it.name + " من الشريط" : "إضافة " + it.name + " إلى الشريط")
                    : (on ? "Remove " + it.name + " from the bar" : "Add " + it.name + " to the bar");
    return '<button class="am-row" data-am="' + esc(it.name) + '" title="' + esc(rowT) + '">'
      + aflagWrap(it)
      + "<b>" + esc(it.name) + "</b>"
      + '<i class="apay">' + Number(it.payout || 0) + "%</i>"
      + '<i class="amstate ' + (open ? "open" : "closed") + '">' + (ar ? (open ? "مفتوح" : "مغلق") : (open ? "Open" : "Closed")) + "</i>"
      + '<span class="am-tog' + (on ? " on" : "") + '" data-amtog="' + esc(it.name) + '" title="' + esc(togT) + '">'
      + icon(on ? "check" : "plus", 11) + "</span></button>";
  };
  const emptyHtml = '<p class="aempty" style="padding:8px">' + (q ? (ar ? "لا توجد عملة مطابقة للبحث" : "No currency matches the search") : (ar ? "لا توجد أصول في هذا القسم" : "No assets in this section")) + '</p>';
  window.__amGen = (window.__amGen || 0) + 1;
  const gen = window.__amGen, STEP = 90;
  let i = 0;
  const paint = function () {
    if (gen !== window.__amGen) return;                 /* a newer render replaced this one */
    const part = rows.slice(i, i + STEP).map(rowHtml).join("");
    if (i === 0) box.innerHTML = part || emptyHtml;
    else box.insertAdjacentHTML("beforeend", part);
    i += STEP;
    if (i < rows.length) requestAnimationFrame(paint);
  };
  paint();
}
/* v3.0.29 (أمر المالك): «لا تنسى نريد ان تفتح على قسم الفوركس تلقائيا» — البطاقة
   تُفتح دائمًا على قسم الفوركس مختارًا تلقائيًا (قائمة الفوركس من أول لحظة)،
   والضغط على فوركس مجددًا يعيد كل الأصول كما هو */
function assetMenuOpen() { AM_CAT = "fx"; $("assetMenu").hidden = false; renderAssetMenu(); try { $("amSearch").focus(); } catch (e) {} }
/* v3.0.90 (طلب المالك: «زر غلقها لماذا عندما نضغط عليه يعلق لثواني لكي يغلق»):
   الإغلاق يرفع رقم التوليد أولًا — أي رسم متأخر قائم (دفعات الصفوف عبر
   requestAnimationFrame) يصبح بلا أثر فورًا، فتنطفئ القائمة في الإطار نفسه
   بلا أي عمل قديم يبقى يستهلك الصفحة بعد الضغطة — وتفريغ صفوف القائمة نفسه
   يُؤجَّل 60ms بعد الاختفاء فلا ثمن في لحظة الإغلاق */
function assetMenuClose() {
  window.__amGen = (window.__amGen || 0) + 1;
  $("assetMenu").hidden = true;
  setTimeout(function () {
    try {
      var m = $("assetMenu"), b = $("amList");
      if (m && b && m.hidden) b.innerHTML = "";
    } catch (e) {}
  }, 60);
}
/* ═════ Sounds — signal chimes + win/loss tones (WebAudio, mute button in the panel) ═════ */
let actx = null, amaster = null, soundOn = true;
try { soundOn = localStorage.getItem("badiSound") !== "0"; } catch (e) {}
function audioCtx() {
  if (!actx) {
    const AC = window.AudioContext || window.webkitAudioContext;
    if (!AC) return null;
    try {
      actx = new AC();
      amaster = actx.createGain(); amaster.gain.value = 0.8;
      const comp = actx.createDynamicsCompressor();
      amaster.connect(comp); comp.connect(actx.destination);
    } catch (e) { return null; }
  }
  if (actx.state === "suspended") { try { actx.resume(); } catch (e) {} }
  return actx;
}
function note(freq, at, dur, o) {
  o = o || {};
  const c = audioCtx(); if (!c) return;
  const t = c.currentTime + at;
  const g = c.createGain(), f = c.createBiquadFilter();
  f.type = "lowpass"; f.frequency.value = o.lp || 7000;
  g.gain.setValueAtTime(0.0001, t);
  g.gain.exponentialRampToValueAtTime(o.vol || 0.2, t + 0.012);
  g.gain.exponentialRampToValueAtTime(0.0001, t + dur);
  g.connect(f); f.connect(amaster);
  [[1, 1]].concat(o.over || [[2, .25], [3, .08]]).forEach((pr) => {
    const osc = c.createOscillator(), og = c.createGain();
    osc.type = o.type || "sine"; osc.frequency.value = freq * pr[0]; og.gain.value = pr[1];
    osc.connect(og); og.connect(g);
    osc.start(t); osc.stop(t + dur + 0.05);
  });
}
/* User request (overlap was still audible): exactly one sound at any moment + a clear gap between any two sounds.
   Any new sound (another signal / result / loss) waits for the previous sound to finish entirely, then a 350 ms gap before it starts,
   scheduled on the AudioContext clock with sample accuracy — two sounds can never cross even if they arrive in the same millisecond,
   and the order is always: signal → its result → the next signal (strict queue, no overtaking) */
let sndBusyUntil = 0;
const SND_GAP = 0.35;                       /* Mandatory gap between the end of any sound and the start of the next */
function sndSlot(dur) {
  const c = audioCtx(); if (!c) return -1;
  const now = c.currentTime;
  const at = sndBusyUntil ? Math.max(0, sndBusyUntil + SND_GAP - now) : 0;
  if (at > 6) return -1;                    /* Queue longer than 6 seconds — drop the new tone instead of stacking */
  sndBusyUntil = now + at + dur;
  return at;
}
/* Unlock audio on the first user touch (browser policy) — like the demo sample file */
document.addEventListener("pointerdown", function () { try { audioCtx(); } catch (e) {} }, { once: true });
/* New signal: BUY = rising two-note chime, SELL = falling two-note chime */
function playSignal(type) {
  if (!soundOn) return;
  /* User request: every signal gets its sound heard — no dropping the second sound; the queue separates sounds with a clear gap instead of clashing */
  const at = sndSlot(0.9);
  if (at < 0) return;
  if (type === "buy") { note(659.25, at, .35); note(987.77, at + .11, .6); }
  else { note(987.77, at, .35); note(659.25, at + .11, .6); }
}
/* Result: WIN = bright rising arpeggio, LOSS = low soft falling tone */
function playResult(r) {
  if (!soundOn) return;
  /* The packet includes the tone tails (osc.stop 50 ms after the envelope ends) so the next sound does not start over a tail */
  const at = sndSlot(r === "win" ? 1.3 : 1.1);
  if (at < 0) return;
  if (r === "win") {
    [523.25, 659.25, 783.99].forEach((f, i) => note(f, at + i * .09, .35, { vol: .17 }));
    note(1046.5, at + .27, .9, { vol: .2 });
  } else {
    note(196.00, at, .45, { type: "triangle", vol: .26, lp: 900, over: [[2, .12]] });
    note(146.83, at + .17, .75, { type: "triangle", vol: .26, lp: 800, over: [[2, .1]] });
  }
}
function renderSigSound() {
  const b = $("sigSound");
  if (!b) return;
  b.innerHTML = icon(soundOn ? "volume" : "volumex", 14);
  b.title = soundOn ? "Mute the signal sounds" : "Unmute the signal sounds";
}
function toggleSound() {
  soundOn = !soundOn;
  try { localStorage.setItem("badiSound", soundOn ? "1" : "0"); } catch (e) {}
  renderSigSound();
  if (soundOn) playSignal("buy");
}

/* ═════ Signals history — fed by the desktop bridge from the user's indicators ═════
   Demo card: always black + BUY/SELL badge + pair flag + duration, indicator and time,
   and the WIN/LOSS result arrives from the engine after the timeframe ends. Clicking it opens its currency chart */
var SIGS = [];
/* ═══ v3.0.49 (أمر المالك): «قسم الهيستوري لماذا لا تحفض فيه السجل يجب ان تحفض
   السجل تبع الاشارات هناك عندما تنتهي وتضهر نتيجتها» — الإشارة التي تنتهي مدتها
   وتظهر نتيجتها (WIN/LOSS) تُنقل كاملة إلى السجل بدل حذفها، والسجل يُخزن في
   localStorage فيبقى بعد إغلاق التطبيق وإعادة فتحه. الحد 200 إشارة و14 يومًا
   ثم يُهرم الأقدم تلقائيًا حتى لا يتضخم المخزن أبدًا ═══ */
var SIG_HIST_KEY = "badiSigHistory";
var SIG_HIST_MAX = 200;
var SIG_HIST_DAYS = 14;
function loadSigHist() {
  try {
    const raw = localStorage.getItem(SIG_HIST_KEY);
    if (!raw) return [];
    const arr = JSON.parse(raw);
    if (!Array.isArray(arr)) return [];
    const minAt = Date.now() - SIG_HIST_DAYS * 86400000;
    const out = [];
    for (const g of arr) {
      if (!g || typeof g !== "object") continue;
      if (!(g.result === "win" || g.result === "loss")) continue;      /* settled signals only */
      if (!Number.isFinite(Number(g.at)) || Number(g.at) < minAt) continue;  /* too old — drop */
      out.push({ asset: String(g.asset || ""), tf: String(g.tf || ""),
                 dir: g.dir === "down" ? "down" : "up", price: Number(g.price || 0),
                 indicator: String(g.indicator || ""), at: Number(g.at),
                 durSec: Number(g.durSec || 0), result: g.result, settledAt: Number(g.settledAt || g.at),
                 card: normSigCard(g.card) });
      if (out.length >= SIG_HIST_MAX) break;
    }
    return out;
  } catch (e) { return []; }
}
function saveSigHist() {
  try { localStorage.setItem(SIG_HIST_KEY, JSON.stringify(SIG_HIST)); } catch (e) {}
}
/* A finished signal moves into the saved history — newest first (owner order v3.0.49) */
function sigToHist(g) {
  if (!g || !g.result) return;
  g.settledAt = Date.now();
  delete g.expired;
  SIG_HIST.unshift(g);
  if (SIG_HIST.length > SIG_HIST_MAX) SIG_HIST.length = SIG_HIST_MAX;
  saveSigHist();
}
var SIG_HIST = loadSigHist();
if (SIG_HIST.length) saveSigHist();   /* v3.0.49: تطبيع المخزن عند الإقلاع — الحد 200 والمدة 14 يومًا يُطبَّقان على المخزن نفسه */
/* Red badge = UNREAD signals (user request): it counts the signals that arrived while the card was
   closed (or while the History tab was shown) and drops to zero the moment the user opens the card */
var SIG_UNREAD = 0;
/* Active signals-panel tab: "sig" = signals running now, "hist" = finished history (user request) */
var SIG_TAB = "sig";
function setSigTab(tab) {
  SIG_TAB = (tab === "hist") ? "hist" : "sig";
  const a = $("sigTabSig"), b = $("sigTabHist");
  if (a) a.classList.toggle("on", SIG_TAB === "sig");
  if (b) b.classList.toggle("on", SIG_TAB === "hist");
  /* Back on the running-signals tab with the card open = everything is seen — clear the badge */
  if (SIG_TAB === "sig") {
    const p = $("sigPane");
    if (p && !p.classList.contains("off")) SIG_UNREAD = 0;
  }
  renderSignals();
}
/* Tab labels with the count of each section + the panel title — Arabic/English following the app language */
function updateSigTabs() {
  const ar = window.__BADI_LANG__ === "ar";
  let pend = 0;
  for (const g of SIGS) { if (!g.result && !g.expired) pend++; }
  const done = SIG_HIST.length;   /* v3.0.49: عدّاد السجل = عدد الإشارات المحفوظة فعليًا */
  const a = $("sigTabSig"), b = $("sigTabHist");
  if (a) a.innerHTML = (ar ? "الإشارات" : "Signals") + " <b>" + pend + "</b>";
  if (b) b.innerHTML = (ar ? "السجل" : "History") + " <b>" + done + "</b>";
  const tEl = $("sigTitle");
  if (tEl) tEl.textContent = ar ? "الإشارات" : "Signals";
}
/* Signal card stylable from the indicator itself (user request):
   signal({…, card: "free HTML"}) or card:{html, bg, accent, color} — the card is not fixed */
function normSigCard(c) {
  try {
    if (!c) return null;
    if (typeof c === "string") c = { html: c };
    if (typeof c !== "object") return null;
    const html = String(c.html || "");
    if (!html.trim()) return null;
    const clean = (v) => String(v || "").replace(/"/g, "'").slice(0, 120);
    return { html: html.slice(0, 6000), bg: clean(c.bg), accent: clean(c.accent), color: clean(c.color) };
  } catch (e) { return null; }
}
window.__badiPushSignal = function (s) {
  try {
    SIGS.unshift({ asset: String(s.asset || ""), tf: String(s.tf || ""),
                   dir: s.dir === "down" ? "down" : "up", price: Number(s.price || 0),
                   indicator: String(s.indicator || ""), at: Date.now(),
                   durSec: Number(s.durSec || 0), result: null,
                   card: normSigCard(s.card) });
    if (SIGS.length > 60) SIGS.length = 60;
    /* Unread badge: a signal that arrives while the card is closed (or the History tab is on)
       is unread — the badge clears when the user actually sees the signals list (user request) */
    const sp = $("sigPane");
    if (!sp || sp.classList.contains("off") || SIG_TAB !== "sig") SIG_UNREAD++;
    renderSignals();
    playSignal(s.dir === "down" ? "sell" : "buy");
  } catch (e) {}
};
/* The signal result (WIN/LOSS) arrives from the desktop engine after the duration ends */
window.__badiSigResult = function (r) {
  try {
    /* v3.0.49 (أمر المالك): «يجب ان تحفض السجل تبع الاشارات هناك عندما تنتهي
       وتضهر نتيجتها» — عند تسوية المحرك تُستكمل البطاقة بالنتيجة وتُنقل إلى
       السجل المحفوظ بدل حذفها (الأمر القديم بحذفها أُلغي)، وصوت WIN/LOSS
       كما هو. ═══ */
    for (let i = SIGS.length - 1; i >= 0; i--) {
      const g = SIGS[i];
      if (!g.result && g.asset === String(r.asset || "") && g.tf === String(r.tf || "") && g.dir === (r.dir === "down" ? "down" : "up")) {
        g.result = r.result === "win" ? "win" : "loss";
        sigToHist(g);
        SIGS.splice(i, 1);
        break;
      }
    }
    renderSignals();
    playResult(r.result === "win" ? "win" : "loss");
  } catch (e) {}
};
/* fallback (browser mode only): resolve locally from the pane price after the duration */
function sigLocalResolve() {
  if (window.__BADI_EMBEDDED) return;
  let changed = false;
  for (const g of SIGS) {
    if (g.result || !g.durSec || Date.now() - g.at < g.durSec * 1000) continue;
    const i = paneIdxByAsset(g.asset);
    const p = i >= 0 ? panes[i] : null;
    const px = p && p.dataArr.length ? p.dataArr[p.dataArr.length - 1].close : g.price;
    g.result = ((g.dir === "up" && px > g.price) || (g.dir === "down" && px < g.price)) ? "win" : "loss";
    sigToHist(g);   /* v3.0.49: مسار المتصفح يسجل في السجل المحفوظ بنفس الطريقة */
    changed = true;
    playResult(g.result);
  }
  if (changed) {
    /* settled cards left the running list — they live in SIG_HIST now */
    for (let i = SIGS.length - 1; i >= 0; i--) if (SIGS[i].result) SIGS.splice(i, 1);
    renderSignals();
  }
}
function sigCard(g) {
  const buy = g.dir === "up";
  const it = BOARD.filter((x) => x.name === g.asset)[0] || {};
  const t = new Date(g.at);
  const pad = (n) => String(n).padStart(2, "0");
  const etime = pad(t.getHours()) + ":" + pad(t.getMinutes()) + ":" + pad(t.getSeconds());
  /* Card designed from the indicator itself (user request): card: '<b>…</b>' or {html, bg, accent, color} */
  if (g.card && String(g.card.html || "").trim()) {
    let st = "";
    if (g.card.bg) st += "background:" + g.card.bg + ";";
    if (g.card.accent) st += "--sc:" + g.card.accent + ";";
    if (g.card.color) st += "color:" + g.card.color + ";";
    /* v3.0.49: بطاقة السجل المصممة يدويًا تحمل علامة WIN/LOSS عائمة فوق التصميم
       نفسه حتى لا تضيع النتيجة في بطاقة المؤشر المخصصة */
    const resBadge = g.result
      ? '<span class="sig-res ' + g.result + ' sig-res-float"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3.4" stroke-linecap="round" stroke-linejoin="round">' + (g.result === "win" ? '<path d="M5 12.5l4.5 4.5L19 7"/>' : '<path d="M6 6l12 12M18 6L6 18"/>') + "</svg>" + (g.result === "win" ? "WIN" : "LOSS") + "</span>"
      : "";
    return '<article class="sigcard custom ' + (buy ? "buy" : "sell") + '" data-asset="' + esc(g.asset) + '"'
      + (st ? ' style="' + st + '"' : "") + ' title="' + esc(g.asset) + " — open its chart\">"
      + resBadge + String(g.card.html) + "</article>";
  }
  const arrow = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3.2" stroke-linecap="round" stroke-linejoin="round">' + (buy ? ICONS.up : ICONS.down) + "</svg>";
  const res = g.result
    ? '<span class="sig-res ' + g.result + '"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3.4" stroke-linecap="round" stroke-linejoin="round">' + (g.result === "win" ? '<path d="M5 12.5l4.5 4.5L19 7"/>' : '<path d="M6 6l12 12M18 6L6 18"/>') + "</svg>" + (g.result === "win" ? "WIN" : "LOSS") + "</span>"
    : '<span class="sig-etime">' + etime + "</span>";
  return '<article class="sigcard ' + (buy ? "buy" : "sell") + '" data-asset="' + esc(g.asset) +
      '" title="' + esc(g.asset) + " — open its chart\">"
    + '<div class="sig-top">' + res + '<span class="sig-badge">' + arrow + (buy ? "BUY" : "SELL") + "</span></div>"
    + '<h3 class="sig-pair">' + aflagWrap(it) + esc(g.asset || "—") + "</h3>"
    + '<div class="sig-rows">'
    + '<div class="sig-row"><span>' + (window.__BADI_LANG__ === "ar" ? "المدة" : "Duration") + "</span><b>" + esc(g.tf || "—") + "</b></div>"
    + '<div class="sig-row"><span>' + (window.__BADI_LANG__ === "ar" ? "المؤشر" : "Indicator") + '</span><b class="sig-ind">' + esc(g.indicator || "—") + "</b></div>"
    + '<div class="sig-row"><span>' + (window.__BADI_LANG__ === "ar" ? "الدخول" : "Entry") + "</span><b>" + etime + " · " + (isFinite(g.price) ? g.price : "—") + "</b></div>"
    + "</div></article>";
}
/* Red count badge on the open/close card button — unread signals (user request):
   counts what arrived while the card was closed, clears the moment the user opens it */
function updateSigBadge() {
  const bd = $("sigBadge");
  if (!bd) return;
  bd.textContent = SIG_UNREAD > 99 ? "99+" : String(SIG_UNREAD);
  bd.hidden = SIG_UNREAD === 0;
}
function renderSignals() {
  const box = $("sigList");
  if (!box) return;
  updateSigTabs();
  updateSigBadge();
  /* v3.0.49: السجل يعرض الإشارات المحفوظة (SIG_HIST) — كانت تُعرض قائمة فارغة دائمًا
     لأن الأمر القديم كان يقضي بحذف البطاقة عند وصول النتيجة */
  const pend = SIGS.filter((g) => !g.result && !g.expired);
  const list = SIG_TAB === "sig" ? pend : SIG_HIST;
  /* Removed the "N signals" strip from the panel header — its text overflowed its frame as the count grew
     (user note) — the count now shows inside the Signals/History tabs themselves */
  const ar = window.__BADI_LANG__ === "ar";
  /* v3.0.49 (أمر المالك): السجل يسجل الإشارات المنتهية بنتيجتها ويحفظها — الرسائل
     حدّثت لتعكس ذلك بدل جملة «لا تُسجل الإشارات في السجل» القديمة */
  const emptyMsg = SIG_TAB === "sig"
    ? (ar ? "الإشارات الجارية من مؤشراتك تظهر هنا — شراء/بيع وعلم الزوج والمدة والمؤشر وتوقيت الدخول. عند انتهاء مدتها وتظهر نتيجتها تُسجل في السجل وتُحفظ."
          : "Current signals from your indicators appear here — BUY/SELL, the currency flag, duration, indicator and entry time. When a signal ends and shows its result it is recorded in the saved History.")
    : (ar ? "الإشارات المنتهية مع نتيجتها تُسجل هنا تلقائيًا وتُحفظ حتى بعد إغلاق التطبيق — انقر البطاقة لفتح شارت زوجها."
          : "Finished signals with their WIN/LOSS result are recorded here automatically and saved even after the app closes — click a card to open its currency chart.");
  box.innerHTML = list.length === 0
    ? '<p class="sig-empty">' + emptyMsg + "</p>"
    : list.map(sigCard).join("");
}

/* ═════ Trading section fully removed (user request) — only the signals log is kept ═════ */

function bindEvents() {
  /* timeframe buttons apply to the ACTIVE pane (its own timeframe) */
  $("tfGroup").addEventListener("click", function (e) {
    const b = e.target.closest(".tf");
    const p = aPane();
    if (!b || !p || b.dataset.tf === p.tf) return;
    setPaneAsset(activePane, p.asset, b.dataset.tf);
    renderTf();
  });
  $("edNewBtn").addEventListener("click", openNewModal);
  $("edCloseBtn").addEventListener("click", closeEditor);
  /* BADI: encrypted export and import — actually executed on the desktop side (the key stays inside the app) */
  function encSend(cmd) {
    if (window.__badiSend) window.__badiSend(cmd, "1");
    else log("info", "BADI works inside the desktop app only");
  }
  $("badiEnc").addEventListener("click", function () {
    const f = activeFile();
    if (!f || f.kind === "py") { log("err", "BADI: JavaScript indicators only — a Python file cannot be encrypted"); return; }
    if (!f.code || !f.code.trim()) { log("err", "BADI: there is no code to encrypt"); return; }
    saveNow();
    encSend("badi-export");
  });
  $("badiImp").addEventListener("click", function () { encSend("badi-import"); });
  $("badiImpEmpty").addEventListener("click", function () { encSend("badi-import"); });
  $("assetChips").addEventListener("click", function (e) {
    /* × inside the card = remove the currency from the strip only and never open the chart (user request) */
    const d = e.target.closest("[data-del]");
    if (d) { toggleAsset(d.dataset.del); return; }
    const c = e.target.closest("[data-asset]");
    if (c) openAssetChart(c.dataset.asset);
  });
  /* currency list popup: + opener, search box, row click = add to the bar + open chart,
     tog icon = strip only, click-outside closes */
  $("assetAdd").addEventListener("click", function (e) {
    e.stopPropagation();
    if ($("assetMenu").hidden) assetMenuOpen(); else assetMenuClose();
  });
  /* v3.0.88 (طلب المالك): علامة الـ× داخل رأس القائمة تغلقها فورًا */
  $("amX").addEventListener("click", function (e) { e.stopPropagation(); assetMenuClose(); });
  $("assetMenu").addEventListener("click", function (e) { e.stopPropagation(); });
  /* v3.0.27: أقسام القائمة — الضغط على قسم يُظهر أصوله فقط، والضغط عليه مجددًا يعيد كل الأصول */
  $("amCats").addEventListener("click", function (e) {
    const b = e.target.closest("[data-amcat]");
    if (!b) return;
    AM_CAT = (AM_CAT === b.dataset.amcat) ? "" : b.dataset.amcat;
    renderAssetMenu();
  });
  $("amSearch").addEventListener("input", renderAssetMenu);
  $("amList").addEventListener("click", function (e) {
    const r = e.target.closest("[data-am]");
    if (!r) return;
    const n = r.dataset.am;
    /* Small toggle icon = add/remove from the strip only, without opening the chart */
    if (e.target.closest("[data-amtog]")) { toggleAsset(n); return; }
    /* Clicking the currency itself = both together: added to the strip if missing, then its chart opens immediately (user request) */
    if (addedNames().indexOf(n) < 0) toggleAsset(n);
    assetMenuClose();
    openAssetChart(n);
  });
  document.addEventListener("click", function (e) {
    if (!$("assetMenu").hidden && !e.target.closest("#assetMenu") && !e.target.closest("#assetAdd")) assetMenuClose();
  });
  /* currency strip scrolling: two arrows + a small draggable scrollbar */
  $("assetPrev").addEventListener("click", function () {
    $("assetChips").scrollBy({ left: -220, behavior: "smooth" });
  });
  $("assetNext").addEventListener("click", function () {
    $("assetChips").scrollBy({ left: 220, behavior: "smooth" });
  });
  /* Mouse wheel scrolls the currency strip horizontally — replacement for the removed mini scrollbar (user request) */
  $("assetChips").addEventListener("wheel", function (ev) {
    if (Math.abs(ev.deltaY) > Math.abs(ev.deltaX)) { this.scrollLeft += ev.deltaY; ev.preventDefault(); }
  }, { passive: false });
  /* multi-chart: click a pane selects it (light border) — signals cards open their chart */
  $("gridHost").addEventListener("click", function (e) {
    const pn = e.target.closest(".pane");
    if (pn) setPaneActive(Number(pn.dataset.pane));
  });
  $("sigList").addEventListener("click", function (e) {
    const card = e.target.closest("[data-asset]");
    if (card) openAssetChart(card.dataset.asset);
  });
  $("edToggle").addEventListener("click", function () {
    editorOpen = !editorOpen;
    if (editorOpen) badiSend("rescan", "1");   /* Scan the BadiCharts folder when the editor opens */
    renderEdToggle(); applyEdW();
    window.dispatchEvent(new Event("resize"));
  });
  /* Open-app-folder button (BadiCharts) — the user drops indicators and tools directly into it */
  $("dirBtn").addEventListener("click", function () { badiSend("opendir"); });
  /* ═══ v3.0.38 (أمر المالك): زر تنزيل شموع العملة المفتوحة — بطاقة JSON / TXT / CSV،
     والملف ينزل في مجلد التطبيق BadiCharts/Candles بين مجلد المؤشرات والأدوات.
     الزر يظهر داخل التطبيق فقط (صفحة المتصفح المستقلة بلا جسر ملفات).
     v3.0.47 (أمر المالك): «في زر تنزيل الشموع ضع دائرة تحميل تضهر للمستخدم
     انه تم تنزيل الشموع» — من لحظة اختيار النوع تدور دائرة تحميل على الزر
     نفسه، وعند إشارة الجسر (dlDone) تتحول لعلامة صح خضراء «تم التنزيل» ثم
     ترجع لأيقونتها؛ الفشل × حمراء. عناصر عرض فقط — لا مساس للسرفر ولا لجلب
     الشموع، ومهلة أمان 6 ثوان تعيد الزر لحالتها لو ما وصلت إشارة. ═══ */
  const _dlBtn = $("dlCandles");
  let _dlState = "idle", _dlBackT = null, _dlSafeT = null;
  function dlCandlesPaint(state) {
    if (!_dlBtn) return;
    _dlState = state;
    if (state === "load") _dlBtn.innerHTML = '<span class="dlspin"></span><span class="btxt">Candles</span>';
    else if (state === "ok") _dlBtn.innerHTML = '<span class="dl-ok">' + icon("check", 15) + '</span><span class="btxt">Candles</span>';
    else if (state === "err") _dlBtn.innerHTML = '<span class="dl-err">' + icon("x", 15) + '</span><span class="btxt">Candles</span>';
    else _dlBtn.innerHTML = icon("dl", 14) + '<span class="btxt">Candles</span>';
    _dlBtn.classList.toggle("dling", state === "load");
  }
  function dlCandlesDone(ok) {
    if (_dlState !== "load") return;
    clearTimeout(_dlSafeT);
    dlCandlesPaint(ok ? "ok" : "err");
    clearTimeout(_dlBackT);
    _dlBackT = setTimeout(function () { dlCandlesPaint("idle"); }, ok ? 1900 : 2400);
  }
  /* v3.0.47: دوال الزر داخل bindEvents (ليست عامة) — تُعرَض إشارة نهاية
     التنزيل على window لتمرّرها بطاقة الجسر (__badiApp.dlDone في BRIDGE_POST) */
  window.__badiDlDone = dlCandlesDone;
  /* dlDone hook: داخل BRIDGE_POST نفسه (كائن __badiApp يُعاد تعريفه بعد سكربت
     الصفحة) — يمرر إشارة نهاية التنزيل إلى dlCandlesDone هنا */
  function dlCandlesPick(fmt) {
    $("dlCandlesModal").hidden = true;
    clearTimeout(_dlBackT); clearTimeout(_dlSafeT);
    dlCandlesPaint("load");
    badiSend("candles-save", fmt);
    _dlSafeT = setTimeout(function () { dlCandlesDone(false); }, 6000);
  }
  const _dlM = $("dlCandlesModal");
  if (_dlM) {
    if (!window.__BADI_EMBEDDED) { const _db = $("dlCandles"); if (_db) _db.style.display = "none"; }
    $("dlCandles").addEventListener("click", function () { _dlM.hidden = false; });
    _dlM.addEventListener("click", function (e) { if (e.target === _dlM) _dlM.hidden = true; });
    /* v3.0.53 (أمر المالك): × رأس البطاقة يغلق بطاقة تنزيل الشموع فورًا */
    const _dlx = $("dlClose");
    if (_dlx) _dlx.addEventListener("click", function () { _dlM.hidden = true; });
    const _dj = $("dlJson"), _dt2 = $("dlTxt"), _dc = $("dlCsv");
    if (_dj) _dj.addEventListener("click", function () { dlCandlesPick("json"); });
    if (_dt2) _dt2.addEventListener("click", function () { dlCandlesPick("txt"); });
    if (_dc) _dc.addEventListener("click", function () { dlCandlesPick("csv"); });
  }
  /* ═══ v3.0.51 (أمر المالك): زر «نوع الشموع» جنب زر بوت تلجرام — يفتح بطاقة
     بكل أنواع الشموع التي تدعمها المكتبة؛ الاختيار (ctApply) يُطبَّق على كل
     اللوحات المفتوحة ويُحفظ، والنوع الحالي مُعلَّم في البطاقة ═══ */
  const _ctM = $("ctModal");
  if (_ctM) {
    const _ctb = $("ctBtn");
    if (_ctb) _ctb.addEventListener("click", function () { renderCtCard(); _ctM.hidden = false; });
    _ctM.addEventListener("click", function (e) { if (e.target === _ctM) _ctM.hidden = true; });
    const _ctx = $("ctClose");
    if (_ctx) _ctx.addEventListener("click", function () { _ctM.hidden = true; });
    const _ctl = $("ctList");
    if (_ctl) _ctl.addEventListener("click", function (e) {
      const tg = e.target.closest ? e.target.closest("[data-ct]") : null;
      if (!tg) return;
      ctApply(tg.getAttribute("data-ct"));
      _ctM.hidden = true;
      const t = CT_LIST.filter(function (x) { return x.id === CT_TYPE; })[0];
      const arC = window.__BADI_LANG__ === "ar";
      log("ok", arC ? "✦ صار نوع الشموع: " + t.ar : "✦ Candle type set to " + t.en);
    });
  }
  /* ═══ v3.0.39 (أمر المالك): زر «أدواتي» جنب زر بوت تلجرام — يفتح بطاقة القائمة
     (تبدأ فارغة تمامًا) وكل صف فيها: اسم الأداة + إضافة إلى الشارت أو حذف منه
     + × لإزالتها من القائمة فقط. الزر في شريط المحرر هو الطريقة الوحيدة لإدراج
     أداة في القائمة — لا إضافة تلقائية أبدًا. ═══ */
  const _mtM = $("myToolsModal");
  if (_mtM) {
    const _mtb = $("myToolsBtn");
    if (_mtb) _mtb.addEventListener("click", function () { renderMyToolsMenu(); _mtM.hidden = false; });
    _mtM.addEventListener("click", function (e) { if (e.target === _mtM) _mtM.hidden = true; });
    /* v3.0.40 (أمر المالك): «وبطاقتها ضع فيها ايضا علامة اكس لغلقها» — × رأس البطاقة تغلقها */
    const _mtx = $("mtClose");
    if (_mtx) _mtx.addEventListener("click", function () { _mtM.hidden = true; });
    const _mtl = $("mtList");
    if (_mtl) _mtl.addEventListener("click", function (e) {
      const tg = e.target.closest("button");
      if (!tg) return;
      if (tg.dataset.mtt) myToolsToggleChart(tg.dataset.mtt);          /* إضافة/حذف من الشارت */
      else if (tg.dataset.mtx) removeToolFromMyTools(tg.dataset.mtx);  /* إزالة من القائمة فقط */
    });
  }
  /* v3.0.39: زر شريط المحرر — يظهر للأداة فقط (renderEdBar) والنقر يضيفها إلى
     قائمة «أدواتي» يدويًا؛ إن كانت مدرجة أزالها من القائمة (الملف يبقى) */
  const _etl = $("edToolList");
  if (_etl) _etl.addEventListener("click", function () {
    const f = activeFile();
    if (!f || f.kind !== "tool") return;
    const arL = window.__BADI_LANG__ === "ar";
    if (!isToolInMyTools(f.id)) {
      addToolToMyTools(f);
      log("ok", arL ? "✦ أُضيفت «" + f.fileName + "» إلى قائمة أدواتي — تجدها في زر أدواتي جنب بوت تلجرام"
                    : "✦ Added \u201c" + f.fileName + "\u201d to MY TOOLS — open the My Tools button next to the Telegram bot");
    } else {
      removeToolFromMyTools(f.id);
      log("info", arL ? "أُزيلت «" + f.fileName + "» من قائمة أدواتي (الملف يبقى في المحرر)"
                      : "Removed \u201c" + f.fileName + "\u201d from MY TOOLS (the file stays in the editor)");
    }
  });
  $("fitBtn").addEventListener("click", function () { const ch = aChart(); if (ch) ch.resetView(); });

  /* Run button: ▶ run / ■ stop / ↻ re-run with the new code */
  $("runBtn").addEventListener("click", function () {
    const f = activeFile();
    if (!f) return;
    if (!f.enabled || editedIds.has(f.id)) runFile(f.id);
    else toggleFile(f.id);
  });
  $("saveBtn").addEventListener("click", saveNow);
  $("delBtn").addEventListener("click", function () { if (activeId) deleteFile(activeId); });
  $("cClear").addEventListener("click", function () { msgs = []; renderConsole(); });
  /* ═══ Console: drag the header up to enlarge + hide/show with a button — size and state saved (user request) ═══ */
  let conH = 84, conMin = false;
  try {
    conH = Math.max(30, parseInt(localStorage.getItem("badiConH") || "84", 10) || 84);
    conMin = localStorage.getItem("badiConMin") === "1";
  } catch (e) {}
  function applyConH(persist) {
    const cb = $("consoleBox");
    if (!cb) return;
    conH = Math.max(30, Math.min(conH, Math.max(140, Math.round(window.innerHeight * 0.6))));
    cb.style.height = conMin ? "24px" : conH + "px";
    cb.classList.toggle("min", conMin);
    /* v3.0.56: حالة الطي للسجل المشترك — عند التوسيع يرسم ما تراكم أثناء الطي */
    window.__badiConMin = conMin;
    if (!conMin && consoleDirty) renderConsole();
    const h = $("cHide");
    if (h) {
      h.innerHTML = icon(conMin ? "chevron-up" : "chevron-down", 12);
      h.title = conMin ? "Show the console" : "Hide the console";
    }
    if (persist) {
      try { localStorage.setItem("badiConH", String(conH)); localStorage.setItem("badiConMin", conMin ? "1" : "0"); } catch (e) {}
    }
  }
  function toggleConMin() { conMin = !conMin; applyConH(true); }
  $("cHide").addEventListener("click", toggleConMin);
  (function () {
    const head = $("consoleHead");
    let drag = null;
    head.addEventListener("mousedown", function (e) {
      if (e.target.closest("button")) return;
      drag = { y: e.clientY, h: conH, wasMin: conMin };
      e.preventDefault();
    });
    window.addEventListener("mousemove", function (e) {
      if (!drag) return;
      const dy = drag.y - e.clientY;                /* Dragging up = bigger */
      if (drag.wasMin) {
        if (dy > 16) { conMin = false; applyConH(); drag.wasMin = false; drag.h = conH; drag.y = e.clientY; }
        return;
      }
      const nh = Math.max(30, drag.h + dy);
      if (nh !== conH) { conH = nh; applyConH(); }
    });
    window.addEventListener("mouseup", function (e) {
      if (!drag) return;
      const moved = Math.abs(e.clientY - drag.y), wasMin = drag.wasMin;
      drag = null;
      if (wasMin && moved < 5) conMin = false;      /* A click on the hidden header is enough to show it */
      applyConH(true);
    });
    head.addEventListener("dblclick", function (e) {
      if (e.target.closest("button")) return;
      toggleConMin();
    });
  })();
  applyConH(false);
  $("sigSound").addEventListener("click", toggleSound);
  /* Signals/History tabs — user request */
  $("sigTabSig").addEventListener("click", function () { setSigTab("sig"); });
  $("sigTabHist").addEventListener("click", function () { setSigTab("hist"); });
  /* v3.0.49: مسح واعٍ للتبويب — تبويب الإشارات يمسح الجارية، وتبويب السجل يمسح
     السجل المحفوظ (ويُخزن المسح فورًا)؛ الأمر القديم كان يمسح SIGS فقط */
  $("sigClear").addEventListener("click", function () {
    if (SIG_TAB === "hist") { SIG_HIST = []; saveSigHist(); }
    else { SIGS = []; SIG_UNREAD = 0; }
    renderSignals();
  });
  $("emptyNew").addEventListener("click", openNewModal);
  $("optIndicator").addEventListener("click", function () {
    wzKind = "indicator";
    this.classList.add("on"); $("optTool").classList.remove("on");
    wzShow(2);
  });
  $("optTool").addEventListener("click", function () {
    wzKind = "tool";
    this.classList.add("on"); $("optIndicator").classList.remove("on");
    wzShow(2);
  });
  $("nfLangJs").addEventListener("click", function () { setNfLang("js"); });
  $("nfLangPy").addEventListener("click", function () { if (!this.disabled) setNfLang("py"); });
  $("wzBack").addEventListener("click", function () { if (wzStep > 1) wzShow(wzStep - 1); });
  $("wzNext").addEventListener("click", wzNext);
  $("wzClose").addEventListener("click", closeNewModal);
  $("nfName").addEventListener("keydown", function (e) {
    if (e.key === "Enter") { e.preventDefault(); wzNext(); }
  });
  if (!window.__BADI_EMBEDDED) $("nfLangPy").style.display = "none";   /* pure web: no Python engine */
  $("newModal").addEventListener("click", function (e) { if (e.target === $("newModal")) closeNewModal(); });
  document.addEventListener("keydown", function (e) {
    if (e.key === "Escape") closeNewModal();
  });

  /* File tabs (event delegation) */
  $("tabsRow").addEventListener("click", function (e) {
    const xb = e.target.closest("[data-x]");
    if (xb) { deleteFile(xb.dataset.x); return; }
    if (e.target.closest("#tabAdd")) { openNewModal(); return; }
    if (e.target.closest("[data-edclose]")) { closeEditor(); return; }
    const tb = e.target.closest(".tab");
    if (tb) openFile(tb.dataset.id);
  });


  /* side panel show/hide (signals) — the function was missing so the panel became fixed and unhidable (user-request fix)
     and per an updated request: one fixed bell button opens and closes the card — no longer hidden when the panel opens */
  function setSigHidden(off) {
    const p = $("sigPane");
    if (p) p.classList.toggle("off", !!off);
    /* Opening the card = the user has seen the signals — the red badge must disappear (user request) */
    if (!off) { SIG_UNREAD = 0; updateSigBadge(); }
    try { localStorage.setItem("badiSigHidden", off ? "1" : "0"); } catch (e) {}
    /* Chart width changed — re-layout the canvas (the library only listens to window.resize) */
    try { window.dispatchEvent(new Event("resize")); } catch (e) {}
  }
  window.setSigHidden = setSigHidden;   /* Exposed for the desktop bridge (__badiApp.setSigHidden) */
  $("sigHide").addEventListener("click", function () { setSigHidden(true); });
  /* The bell itself opens and closes the card — visible in both states, never disappears when signals appear (user request) */
  $("sigShow").addEventListener("click", function () {
    const p = $("sigPane");
    setSigHidden(!p.classList.contains("off"));
  });
  /* Never auto-open the signals panel at boot — the user opens it from the bell button (user request) */
  setSigHidden(true);

  /* Shortcuts: Ctrl+S save / Ctrl+Enter run */
  window.addEventListener("keydown", function (e) {
    if (!(e.ctrlKey || e.metaKey)) return;
    const k = e.key.toLowerCase();
    if (k === "s") {
      e.preventDefault(); e.stopPropagation(); saveNow();
    } else if (k === "enter") {
      e.preventDefault(); e.stopPropagation();
      if (activeId) runFile(activeId);
    }
  }, true);

  /* ═══ v3.0.40 (أمر المالك): «الشارت قلت لك لا تلمسه عند تجميد تكبير وتصغير
     الواجهة يجب ان يبقا حر» — تكبير/تصغير الواجهة يبقى مجمّدًا كما في v3.0.38،
     لكن الشارت يعود حرًا 100%. الجذر: مكتبة BADI-CHARTS-V2 لا تتجاهل Ctrl+عجلة
     — بل تتعامل معها كقرصة التاتش باد وتكبّر الشارت بها (onWheel في v2.33.2:
     pinch out = ctrl+wheel → zoom IN، وهو يمنع تكبير الصفحة بنفسه عبر
     preventDefault فوق منطقة الشارت). حارس v3.0.38 كان يبتلع Ctrl+عجلة على
     window بمرحلة الالتقاط قبل أن تصل للمكتبة فجمّد قرصة الشارت. العلاج:
     • فوق شبكة الشارت (#gridHost): preventDefault فقط بلا stopPropagation —
       الحدث يصل لمكتبة الشارت فتكبّر/تصغّر الشارت بحرية (قرصة اللمس وعجلة
       الفأرة والعجلة الأفقية للسحب كلها كما هي)، ومنع الصفحة محقق أيضًا لأن
       المكتبة نفسها تعمل preventDefault فوق منطقة الرسم.
     • خارج الشارت: preventDefault + stopPropagation — تكبير الصفحة ممنوع
       فتبقى النصوص والأزرار بحجمها الثابت 100% حرفًا كما طلب المالك. ═══ */
  window.addEventListener("wheel", function (e) {
    if (!(e.ctrlKey || e.metaKey)) return;
    const t = e.target;
    if (t && t.closest && t.closest("#gridHost")) { e.preventDefault(); return; }  /* الشارت حر — المكتبة تكبّره بنفسها */
    e.preventDefault(); e.stopPropagation();
  }, { passive: false, capture: true });

  /* Editor resize handle (editor on the right — dragging left widens it) */
  const H = $("resizeHandle");
  let drag = null, lastDisp = 0;
  H.addEventListener("pointerdown", function (e) {
    drag = { x: e.clientX, w: editorW };
    H.setPointerCapture(e.pointerId);
  });
  H.addEventListener("pointermove", function (e) {
    if (!drag || window.innerWidth < 720) return;  /* v3.0.15: نفس كسر 720px */
    const dx = e.clientX - drag.x;
    editorW = clampW(drag.w - dx);
    applyEdW();
    const now = performance.now();
    if (now - lastDisp > 90) { lastDisp = now; window.dispatchEvent(new Event("resize")); }
  });
  H.addEventListener("pointerup", function (e) {
    if (!drag) return;
    drag = null;
    try { H.releasePointerCapture(e.pointerId); } catch (err) {}
    window.dispatchEvent(new Event("resize"));
  });
  H.addEventListener("dblclick", function () {
    editorW = 430; applyEdW(); window.dispatchEvent(new Event("resize"));
  });

  window.addEventListener("resize", applyEdW);
  /* ═══ v3.0.15: شبكة إعادة القياس ضد التشوه (تقرير المالك: «عندما نريد تصغير
     التطبيق يتشوه الشارت») ═══
     المكتبة تعيد القياس عبر ResizeObserver + حدث window.resize، لكن أثناء سحب
     سريع لحافة النافذة قد تتأخر طبقة WebGL الملتصقة فوق الكانفاس أو تبقى آخر
     إطارات مرسومة على مقاس قديم (الشموع تظهر مشدودة). العلاج على طبقتين:
     1) فورًا مع كل حدث: إعادة لصق موضع/مقاس طبقة GL على rect الكانفاس (رخيصة
        ومتكررة بلا ضرر).
     2) بعد استقرار الحجم 140ms: لو كان مقاس الكانفاس الحقيقي مختلفًا عن W/H
        المسجلة عند المكتبة (أي أن مسار المكتبة فاته التغيير) إعادة قياس كاملة:
        updateLayout + invalidateTimeMarks + autoScale + invalidate. وإذا كان
        المقاس متطابقًا نتجاوز — حتى لا نصف مقياس السعر اليدوي عند الأحداث
        الاصطناعية التي يطلقها مقبض المحرر. */
  let __rszT = 0;
  window.addEventListener("resize", function () {
    window.__badiLastResizeAt = performance.now();   /* v3.0.84: نبض انفجار التكبير/التصغير */
    (typeof panes !== "undefined" && panes.forEach ? panes : []).forEach(function (p) {
      const ch = p && p.chart; if (!ch) return;
      try { if (ch._glBackend && ch._glBackend.syncPosition) ch._glBackend.syncPosition(p.cv); } catch (e) {}
      /* v3.0.83: رسم متزامن داخل حدث التغيير نفسه — الكانفاس المُعاد قياسه
         يُرسم قبل أن يؤلف المتصفح إطارًا فارغًا (لا وميض ولا اختفاء أبدًا) */
      try { if (ch.render) ch.render(performance.now()); } catch (e) {}
      /* v3.0.84: تثبيت ستارة التجميد (لقطة موثقة بكسليًا) فوق الشارت — الفراغ مستحيل */
      try { __badiVeilPin(p); } catch (e) {}
    });
    clearTimeout(__rszT);
    __rszT = setTimeout(function () {
      (typeof panes !== "undefined" && panes.forEach ? panes : []).forEach(function (p) {
        const ch = p && p.chart; if (!ch) return;
        let r = null;
        try { r = p.cv.getBoundingClientRect(); } catch (e) {}
        if (!r || r.width < 2 || r.height < 2) return;          /* مخفي/منهار — المكتبة تلتقطه عند العودة */
        if (Math.floor(r.width) === ch.W && Math.floor(r.height) === ch.H) {
          try { if (ch.render) ch.render(performance.now()); } catch (e) {}
          return;                                               /* المقاس محدث بالفعل */
        }
        try { ch.updateLayout && ch.updateLayout(); } catch (e) {}
        try { ch.invalidateTimeMarks && ch.invalidateTimeMarks(); } catch (e) {}
        try { ch.autoScale && ch.autoScale(); } catch (e) {}
        try { ch.invalidate && ch.invalidate(); } catch (e) {}
        try { if (ch.render) ch.render(performance.now()); } catch (e) {}
      });
    }, 140);
    /* v3.0.84: محاولة ذوبان سريعة بعد الاستقرار — الاستقصاء 120ms يكمل إن تأخر الرسم */
    setTimeout(function () {
      (typeof panes !== "undefined" && panes.forEach ? panes : []).forEach(function (p) {
        try { __badiVeilMaybeFade(p); } catch (e) {}
      });
    }, 200);
  });
  document.addEventListener("visibilitychange", function () { if (document.hidden) saveFiles(files); });
  window.addEventListener("beforeunload", function () { saveFiles(files); });
  /* v3.0.83→84 (أمر المالك: «قلنا يجب ان لا يختفي ولا شيء وتصغر وتكبر دون اختفاء»):
     ستارة v3.0.80/82 حُذفت (كانت هي نفسها سبب الاختفاء: لقطة فارغة تجتاز فحص
     الطول بلا أي تحقق بكسلي). v3.0.84 يعيدها صحيحة: لقطة بنمط زر الكاميرا
     (render ثم قراءة بنفس المهمة) + تحقق بكسلي حقيقي (ألفا 32×24 ≥ 6) — الفارغ
     لا يُثبَّت أبدًا، والذوبان يتطلب إطارًا حقيقيًا موثقًا بالمقاس الجديد بعد
     التثبيت (أو سقف 4 ثوانٍ)، وكل حدث تغيير يعيد تثبيتها فورًا بلا انتقال. */
}
function clampW(v) {
  /* v3.0.15: أرضية مرنة — في النوافذ الصغيرة (<900px) يسمح بمحرر أضيق (220px)
     حتى يبقى للشارت أكبر مساحة ممكنة بلا انضغاط */
  const max = Math.floor(window.innerWidth * 0.62);
  const min = window.innerWidth < 900 ? 220 : 300;
  return Math.max(min, Math.min(max, v));
}

/* ───────────── Simple info bar: online · timezone · time · FPS — no currency name (user request) ───────────── */
function startStatusBar() {
  const dot = $("stDot"), conn = $("stConn"), tzEl = $("stTz"),
        clockEl = $("stClock"), fpsEl = $("stFps");
  /* Real frame counter from the render loop */
  let frames = 0, t0 = performance.now();
  (function loop(t) {
    frames++;
    if (t - t0 >= 1000) {
      fpsEl.textContent = Math.max(1, Math.round(frames * 1000 / Math.max(1, t - t0))) + " FPS";
      frames = 0; t0 = t;
    }
    requestAnimationFrame(loop);
  })(performance.now());
  /* Local timezone like UTC+1 UTC+3 UTC+5:30 */
  const offMin = -new Date().getTimezoneOffset();
  const ab = Math.abs(offMin), hh = Math.floor(ab / 60), mm = ab % 60;
  tzEl.textContent = "UTC" + (offMin < 0 ? "-" : "+") + hh + (mm ? ":" + String(mm).padStart(2, "0") : "");
  /* Status and clock — refresh every half second (the text follows the app language) */
  const ar = function () { return window.__BADI_LANG__ === "ar"; };
  /* Fixed user ID — click to copy (user request) */
  const uidEl = $("stUid");
  if (uidEl) {
    uidEl.title = ar() ? "معرّف المستخدم — انقر للنسخ" : "USER ID — click to copy";
    uidEl.addEventListener("click", function () {
      const u = window.__BADI_UID__ || "";
      if (!u) return;
      try { badiSend("copyuid", u); } catch (e) {}
      uidEl.classList.add("copied");
      uidEl.textContent = ar() ? "تم النسخ" : "Copied";
      setTimeout(function () {
        uidEl.classList.remove("copied");
        uidEl.textContent = window.__BADI_UID__ || u;
      }, 1100);
    });
  }
  function tick() {
    /* قرار المالك: السرفر مُنزوع — الحالة الصادقة بلا اتصال: «بدون سرفر» (بنية الشريط كما هي) */
    const qxs = String(window.__BADI_QX_STATE__ || "");
    const srvOn = qxs === "online";
    conn.textContent = (qxs === "connecting" || qxs === "auth") ? (ar() ? "جارٍ الاتصال…" : "Connecting…")
                     : qxs === "lost" ? (ar() ? "إعادة اتصال…" : "Reconnecting…")
                     : srvOn ? (live ? (ar() ? "مباشر" : "Live") : (ar() ? "متصل" : "Connected"))
                     : (ar() ? "بدون سرفر" : "No server");
    dot.classList.toggle("live", srvOn && !!live);
    clockEl.textContent = new Date().toLocaleTimeString("en-GB", { hour12: false });
  }
  tick();
  setInterval(tick, 500);
}

/* ═══ v3.0.72 stability layer — __badiGuard (fault shield + GL recovery),
   __badiPerf (device tier + hidden-tab pause), __badiSeq (staged boot),
   __badiHealth (heartbeat). The candle path and the library stay untouched ═══ */

/* ───────────────────────── 1 ── __badiGuard — the crash shield ───────────── */
window.__badiGuard = (function () {
  var RING_MAX = 60;              /* remembered faults (bounded — never grows)  */
  var BENCH_AFTER = 5;            /* consecutive faults before a timer is benched */
  var ring = [];                  /* [{k, n, first, last, shown}]                 */
  var benched = {};               /* label -> {n, at} — dead timers stay dead     */
  var installs = 0;

  function kOf(msg, src, ln) {
    return String(msg || "?").slice(0, 160) + "@" + String(src || "?").slice(0, 80) + ":" + (ln || 0);
  }
  function note(k) {
    var t = Date.now();
    for (var i = 0; i < ring.length; i++) {
      if (ring[i].k === k) { ring[i].n++; ring[i].last = t; return ring[i]; }
    }
    var e = { k: k, n: 1, first: t, last: t, shown: false };
    ring.push(e);
    if (ring.length > RING_MAX) ring.shift();
    return e;
  }
  function fmt(e) {
    return e.k.split("@")[0] + (e.n > 1 ? " (×" + e.n + ")" : "");
  }
  /* first sighting of a UNIQUE fault reaches the user ONCE — then silence */
  function tellOnce(e, kind) {
    if (e.shown) return;
    e.shown = true;
    try {
      var ar = window.__BADI_LANG__ === "ar";
      log(kind || "err", ar
        ? "تم التقاط خطأ واسترجاعه دون إيقاف التطبيق — " + fmt(e)
        : "A fault was caught and recovered — the app keeps running — " + fmt(e));
    } catch (_) {}
    try { console.warn("[BadiGuard] recovered:", e.k); } catch (_) {}
  }
  function onFault(msg, src, ln) {
    var e = note(kOf(msg, src, ln));
    tellOnce(e, "err");
    /* a page-killing error nudges the sequencer so remaining stages are not lost */
    try { if (window.__badiSeq && window.__badiSeq.nudge) window.__badiSeq.nudge("fault"); } catch (_) {}
    return true;                  /* window.onerror must return true to stop the default white screen */
  }

  /* guarded call: any throw is absorbed + noted; the fallback is returned */
  function safe(fn, fallback) {
    return function () {
      try { return fn.apply(this, arguments); }
      catch (e) {
        onFault(e && e.message ? e.message : String(e), (e && e.stack) || "", 0);
        return typeof fallback === "function" ? fallback(e) : fallback;
      }
    };
  }
  /* guarded setTimeout: repeated faults bench the label for the session */
  function soon(fn, ms, label) {
    var id = label || "soon";
    if (benched[id]) return 0;
    return setTimeout(function () {
      try { fn(); }
      catch (e) {
        var b = (benched[id] = (benched[id] || { n: 0, at: 0 }));
        b.n++; b.at = Date.now();
        onFault(e && e.message ? e.message : String(e), id, 0);
      }
    }, ms || 0);
  }
  /* guarded setInterval, registry edition — fault counts survive pause/resume */
  var intervals = {};    /* label -> {h, fn, ms, bad, paused} */
  function every(fn, ms, label) {
    var id = label || "every";
    if (benched[id]) return 0;                 /* benched labels stay dead   */
    var e = intervals[id];
    if (e && !e.paused) return e.h;            /* already running — no dupes */
    if (!e) e = intervals[id] = { h: 0, fn: fn, ms: ms || 1000, bad: 0, paused: false };
    function tick() {
      try { e.fn(); e.bad = 0; }
      catch (err) {
        e.bad++;
        onFault(err && err.message ? err.message : String(err), id, 0);
        if (e.bad >= BENCH_AFTER) {
          try { clearInterval(e.h); } catch (_) {}
          e.paused = true;                     /* the entry stays, just parked */
          benched[id] = { n: e.bad, at: Date.now() };
          try {
            var ar = window.__BADI_LANG__ === "ar";
            log("err", ar
              ? "أوقف التطبيق مؤقتًا مهمة معطوبة («" + id + "») بعد " + e.bad + " أخطاء متتالية — باقي التطبيق يعمل طبيعي"
              : "A faulty task («" + id + "») was benched after " + e.bad + " straight errors — the rest of the app keeps working");
          } catch (_) {}
        }
      }
    }
    e.h = setInterval(tick, e.ms);
    e.paused = false;
    return e.h;
  }

  /* pause/resume every registered interval — driven by __badiPerf on tab hide */
  function setPaused(p) {
    for (var k in intervals) {
      var e = intervals[k];
      if (!e || e.paused === p) continue;
      if (p) { try { clearInterval(e.h); } catch (_) {} e.paused = true; }
      else { every(e.fn, e.ms, k); }           /* re-arms; benched stay dead */
    }
  }

  /* WebGL context loss: without this, a GPU hiccup kills the chart forever */
  function installGL(canvas, label) {
    if (!canvas || !canvas.addEventListener || canvas.__badiGL) return;
    canvas.__badiGL = 1;
    installs++;
    function lost(ev) {
      try { ev.preventDefault(); } catch (_) {}     /* required or the context never comes back */
      var e = note("webgl-context-lost@" + label);
      tellOnce(e, "err");
    }
    function restored() {
      var e = note("webgl-context-restored@" + label);
      tellOnce(e, "ok");
      /* the chart must re-measure and repaint after the GPU comes back */
      try {
        var pr = window.__badiPrimary ? window.__badiPrimary() : null;
        var ch = pr && pr.chart;
        if (ch) {
          if (ch.updateLayout) { try { ch.updateLayout(); } catch (_) {} }
          if (ch.autoScale) { try { ch.autoScale(); } catch (_) {} }
          if (ch.invalidate) { try { ch.invalidate(); } catch (_) {} }
        }
      } catch (_) {}
    }
    canvas.addEventListener("webglcontextlost", lost, false);
    canvas.addEventListener("webglcontextrestored", restored, false);
  }

  function install() {
    if (window.__badiGuardInstalled) return;
    window.__badiGuardInstalled = true;
    /* 1) the three global fault gates */
    window.onerror = function (msg, src, ln, col) { return onFault(msg, src, ln); };
    window.addEventListener("error", function (ev) {
      if (ev && ev.error && ev.error instanceof Error) return;   /* onerror already took it */
      onFault(ev && (ev.message || "resource"), (ev && (ev.filename || (ev.target && ev.target.src))) || "resource", (ev && ev.lineno) || 0);
    }, true);
    window.addEventListener("unhandledrejection", function (ev) {
      var r = ev && (ev.reason || (ev.promise && ev.promise.reason));
      onFault((r && (r.message || String(r))) || "unhandled promise", "promise", 0);
    });
    /* 2) every canvas the grid creates gets the GL guards (a watcher — addPane untouched) */
    try {
      var host = document.getElementById("gridHost");
      if (host && window.MutationObserver) {
        var mo = new MutationObserver(function (records) {
          for (var r = 0; r < records.length; r++) {
            var added = records[r].addedNodes || [];
            for (var a = 0; a < added.length; a++) {
              var n = added[a];
              if (!n || !n.querySelectorAll) continue;
              if (n.tagName === "CANVAS") installGL(n, "grid");
              var cvs = n.querySelectorAll ? n.querySelectorAll("canvas") : [];
              for (var c = 0; c < cvs.length; c++) installGL(cvs[c], "grid");
            }
          }
        });
        mo.observe(host, { childList: true, subtree: true });
      }
    } catch (_) {}
  }

  return {
    install: install,
    safe: safe,
    soon: soon,
    every: every,
    onFault: onFault,
    installGL: installGL,
    setPaused: setPaused,
    stats: function () {
      return { faults: ring.length, benched: Object.keys(benched).length, glGuards: installs };
    },
    faults: function () { return ring.slice(); },
    _intervals: intervals
  };
})();

/* ───────────────────────── 2 ── __badiPerf — the weak-device governor ────── */
window.__badiPerf = (function () {
  var tier = 0;                   /* 0 = strong, 1 = mid, 2 = modest, 3 = weak  */
  var demotedAt = 0, demoteToasts = {};
  var lastFps = 0, sampling = false;
  var visPaused = false;
  var probe = { cores: 0, mem: 0, renderer: "", done: false };

  function toastOnce(id, ar, en) {
    if (demoteToasts[id]) return;
    demoteToasts[id] = 1;
    try { log("info", window.__BADI_LANG__ === "ar" ? ar : en); } catch (_) {}
  }

  /* hardware probe — every read is optional; a missing API is never an error */
  function runProbe() {
    try { probe.cores = navigator.hardwareConcurrency || 0; } catch (_) { probe.cores = 0; }
    try { probe.mem = navigator.deviceMemory || 0; } catch (_) { probe.mem = 0; }
    try {
      var c = document.createElement("canvas");
      var gl = c.getContext("webgl") || c.getContext("experimental-webgl");
      if (gl) {
        var ext = gl.getExtension("WEBGL_debug_renderer_info");
        probe.renderer = ext ? String(gl.getParameter(ext.UNMASKED_RENDERER_WEBGL) || "") : "";
      }
      gl = null; c = null;                   /* release the probe context at once */
    } catch (_) { probe.renderer = ""; }
    probe.done = true;
    var weakGL = /swiftshader|software|basic render|llvmpipe|virgl/i.test(probe.renderer || "");
    if (probe.cores && probe.cores <= 2) tier = Math.max(tier, 3);
    else if (probe.mem && probe.mem <= 2) tier = Math.max(tier, 3);
    else if (weakGL) tier = Math.max(tier, 3);
    else if (probe.cores && probe.cores <= 4) tier = Math.max(tier, 2);
    else if (probe.mem && probe.mem <= 4) tier = Math.max(tier, 2);
    else tier = Math.max(tier, 1);
    try { console.log("BADIBOOT perf-probe cores=" + probe.cores + " mem=" + probe.mem + "GB renderer=" + (probe.renderer || "?") + " tier=" + tier); } catch (_) {}
    applyTier();
  }

  /* the levers this PAGE owns — the library's own render loop is never touched */
  function levers() {
    var t = Math.min(3, tier);
    return {
      tier: t,
      liveTickMs: t >= 3 ? 2000 : 1000,          /* candle-feed mirror tick        */
      clockMs: t >= 3 ? 1000 : 500,              /* info-bar clock                 */
      scannerMs: t >= 3 ? 6000 : 3000,           /* multi-currency signal scanner  */
      saveDebounce: t >= 3 ? 900 : 400,          /* editor autosave                */
      idleBoot: t >= 2 ? 60 : 20,               /* ms floor between boot stages   */
      paintGap: t >= 3 ? 90 : (t === 2 ? 70 : 50),/* extra boot gap on weak devices */
      sigPassMs: t >= 3 ? 800 : (t === 2 ? 500 : 250)  /* v3.0.73: min gap between signal passes */
    };
  }
  function applyTier() {
    var t = Math.min(3, tier);
    if (t >= 2) {
      toastOnce("tier" + t,
        "تم ضبط التطبيق على وضع الأداء المناسب لجهازك — التوقيتات صارت أهدأ ليبقى العمل سلسًا",
        "The app tuned itself to your device — timers were calmed down to keep everything smooth");
    }
    try { console.log("BADIBOOT tier=" + t); } catch (_) {}
  }

  function demote(why) {
    if (tier >= 3) return;
    tier++;
    demotedAt = Date.now();
    applyTier();
    toastOnce("demote:" + why,
      "لاحظ التطبيق بطأً في الاستجابة فخفّف الحمل تلقائيًا (" + why + ") — كل شيء يبقى يعمل",
      "The app felt jumpy and eased its own load automatically (" + why + ") — everything keeps working");
  }

  /* long-task observer: the browser tells us whenever the main thread blocks >80ms */
  function watchJank() {
    try {
      if (!window.PerformanceObserver) return;
      var hits = [];
      var po = new PerformanceObserver(function (list) {
        var now = Date.now();
        for (var i = 0; i < list.getEntries().length; i++) hits.push(now);
        while (hits.length && now - hits[0] > 20000) hits.shift();
        if (hits.length >= 5) { hits = []; demote("main-thread blocks"); }
      });
      po.observe({ entryTypes: ["longtask"] });
    } catch (_) {}
  }

  /* duty-cycled FPS sampler: 2s of measurement every 30s — costs nothing */
  function sampleFps() {
    if (sampling || document.hidden) { __badiGuard.soon(sampleFps, 30000, "perf-fps"); return; }
    sampling = true;
    var frames = 0, t0 = performance.now();
    function tick(t) {
      frames++;
      if (t - t0 < 2000) { requestAnimationFrame(tick); return; }
      sampling = false;
      lastFps = Math.round(frames * 1000 / (t - t0));
      try { console.log("BADIBOOT fps=" + lastFps); } catch (_) {}
      if (lastFps > 0 && lastFps < 16) demote("low fps");
    }
    requestAnimationFrame(tick);
    __badiGuard.soon(sampleFps, 30000, "perf-fps");
  }

  /* memory guard — Chromium only; absence is fine */
  var lastTrim = 0;
  function watchMemory() {
    try {
      var m = performance.memory;
      if (m && m.jsHeapSizeLimit && m.usedJSHeapSize / m.jsHeapSizeLimit > 0.85 && Date.now() - lastTrim > 300000) {
        lastTrim = Date.now();
        trim();
        toastOnce("memtrim",
          "نظّف التطبيق ذاكرته الداخلية ليبقى خفيفًا — لم يتوقف أي شيء",
          "The app trimmed its own memory to stay light — nothing was interrupted");
      }
    } catch (_) {}
    __badiGuard.every(watchMemory, 30000, "perf-mem");
  }
  function trim() {
    try { if (window.__badiHealth && window.__badiHealth.trim) window.__badiHealth.trim(); } catch (_) {}
    try { if (window.__BADI_SIG_TRIM) window.__BADI_SIG_TRIM(); } catch (_) {}
    try { if (window.__badiGuard) { var st = window.__badiGuard.stats(); console.log("BADIBOOT trim guards=" + st.glGuards); } } catch (_) {}
  }

  /* hidden = every page timer pauses; back = they return one by one, never a burst */
  function setHidden(h) {
    if (h === visPaused) return;
    visPaused = h;
    try { window.__badiGuard.setPaused(h); } catch (_) {}
    if (h) {
      try { console.log("BADIBOOT hidden — page timers paused"); } catch (_) {}
    } else {
      try { window.__badiSeqVisibleAt = Date.now(); } catch (_) {}
      toastOnce("back",
        "عاد التطبيق للعمل — استأنفت كل المهلات تدريجيًا",
        "The app is back — every timer resumed gradually");
      /* stagger the revival: 400ms then 1200ms — never one burst */
      __badiGuard.soon(function () { applyTier(); }, 400, "perf-back1");
      __badiGuard.soon(function () { try { if (typeof forceRecalc === "function") forceRecalc(); } catch (_) {} }, 1200, "perf-back2");
    }
  }

  function idle(fn, fallbackMs) {
    try {
      if (window.requestIdleCallback) return window.requestIdleCallback(fn, { timeout: fallbackMs || 800 });
    } catch (_) {}
    return setTimeout(function () { fn({ didTimeout: true }); }, fallbackMs || 200);
  }

  function install() {
    if (window.__badiPerfInstalled) return;
    window.__badiPerfInstalled = true;
    runProbe();
    watchJank();
    __badiGuard.soon(sampleFps, 6000, "perf-fps");
    __badiGuard.every(watchMemory, 30000, "perf-mem");
    document.addEventListener("visibilitychange", function () {
      try { setHidden(!!document.hidden); } catch (_) {}
    });
    try { setHidden(!!document.hidden); } catch (_) {}
  }

  return {
    install: install,
    levers: levers,
    idle: idle,
    demote: demote,
    setHidden: setHidden,
    probe: function () { return JSON.parse(JSON.stringify(probe)); },
    fps: function () { return lastFps; },
    tier: function () { return Math.min(3, tier); }
  };
})();

/* ───────────────────────── 3 ── __badiSeq — the boot sequencer ──────────── */
window.__badiSeq = (function () {
  /* stages run one at a time with a real pause (device-tier tuned); a throwing stage is skipped */
  var q = [], pos = 0, running = false, done = false;
  var t0 = 0, marks = [];

  function gapMs(st) {
    var L = window.__badiPerf ? window.__badiPerf.levers() : null;
    var base = (L && L.paintGap) || 60;
    var w = Math.max(10, Math.round((st.gap || 0) + base));
    /* v3.0.73: right after the page becomes visible (the login moment) — one
       extra breath so the window switch itself stays smooth */
    if (window.__badiSeqVisibleAt && Date.now() - window.__badiSeqVisibleAt < 900) w += 300;
    return w;
  }
  function runNext() {
    if (pos >= q.length) {
      done = true;
      try {
        console.log("BADIBOOT sequencer done in " + (Date.now() - t0) + "ms — stages: " +
          marks.map(function (m) { return m.id + "(" + m.ms + "ms" + (m.err ? ",ERR" : "") + ")"; }).join(" "));
      } catch (_) {}
      try { if (window.__badiHealth) window.__badiHealth.bootDone(); } catch (_) {}
      return;
    }
    var st = q[pos++];
    var wait = st.ran ? 0 : gapMs(st);
    setTimeout(function () {
      /* v3.0.73: the stages complete even while the page is hidden — the studio
         loads behind the login screen ON PURPOSE (v3.0.41) so it is READY at
         login; waiting for visibility parked the whole boot and it exploded in
         one burst right after signing in (the remaining after-login block) */
      var s = Date.now();
      try {
        st.fn();
        marks.push({ id: st.id, ms: Date.now() - s, err: false });
      } catch (e) {
        marks.push({ id: st.id, ms: Date.now() - s, err: true });
        try {
          log("err", (window.__BADI_LANG__ === "ar"
            ? "تجاوز التطبيق مرحلة «" + st.id + "» لأنها أحدثت خطأً — باقي المراحل تابعت عاديًا"
            : "Stage «" + st.id + "» was skipped after an error — the rest of the boot continues") + " — " + (e && e.message));
        } catch (_) {}
        try { console.warn("[BadiSeq] stage failed:", st.id, e); } catch (_) {}
      }
      runNext();
    }, wait);
  }
  function start(stages) {
    if (running) return;
    running = true;
    q = stages || [];
    t0 = Date.now();
    try { console.log("BADIBOOT sequencer start — " + q.length + " stages"); } catch (_) {}
    runNext();
  }
  function nudge(why) {
    /* a fault nudges the sequencer; mid-run there is nothing to do (stages are isolated) */
    try { console.log("BADIBOOT sequencer nudge(" + why + ") done=" + done); } catch (_) {}
  }
  return {
    start: start,
    nudge: nudge,
    isDone: function () { return done; },
    marks: function () { return marks.slice(); }
  };
})();

/* ───────────────────────── 4 ── __badiHealth — the self-healing heartbeat ── */
window.__badiHealth = (function () {
  var lastNudge = 0, nudges = 0, loaderT0 = 0, bootAt = Date.now();
  var SAVE_ERR_SHOWN = false;

  function primary() {
    try { return window.__badiPrimary ? window.__badiPrimary() : null; }
    catch (_) { return null; }
  }
  /* v3.0.74 — مراقبة التدفق للقراءة فقط: النبض يعاين بيانات اللوحة نفسها
     (الطول + زمن/إغلاق آخر شمعة)؛ أي تغيّر = التدفق حي ويُعاد طابع
     __badiLastPush من هنا. مسار إرسال الشموع نفسه لا يُلمس إطلاقًا. */
  var __badiFeedSig = "";
  function sampleFeed(pr) {
    try {
      var a = pr && pr.dataArr;
      if (!a || !a.length) return;
      var last = a[a.length - 1];
      var sig = a.length + "|" + last.time + "|" + last.close;
      if (sig !== __badiFeedSig) { __badiFeedSig = sig; window.__badiLastPush = Date.now(); }
    } catch (_) {}
  }

  /* every 8s while visible: layout drift + silent-data checks on the ONE chart */
  function heartbeat() {
    if (document.hidden) return;
    var pr = primary();
    if (!pr || !pr.chart) return;
    sampleFeed(pr);   /* v3.0.74: read-only feed sample — the age stamp lives here now */
    var ch = pr.chart, cv = pr.cv;
    try {
      if (cv && ch.W) {
        var w = Math.floor(cv.clientWidth || 0), h = Math.floor(cv.clientHeight || 0);
        if (w > 50 && h > 50 && (Math.abs(w - ch.W) > 4 || Math.abs(h - ch.H) > 4)) {
          if (ch.updateLayout) { ch.updateLayout(); }
          if (ch.invalidate) { ch.invalidate(); }
        }
      }
    } catch (_) {}
    /* the live feed went quiet? one nudge, then the retry card — never a loop */
    try {
      var lastPush = window.__badiLastPush || 0;
      if (lastPush && Date.now() - lastPush > 30000 && Date.now() - lastNudge > 30000) {
        lastNudge = Date.now(); nudges++;
        if (typeof forceRecalc === "function") forceRecalc();
        if (nudges === 3) {
          log("info", window.__BADI_LANG__ === "ar"
            ? "لم تصل شموع جديدة منذ فترة — التطبيق يراقب الاتصال وسي recovery تلقائيًا"
            : "No fresh candles for a while — the app is watching the feed and will recover on its own");
        }
      }
    } catch (_) {}
    /* stuck loading overlay → the real retry card after 25s */
    try {
      var ov = document.getElementById("libLoading");
      if (ov && !ov.hidden) {
        if (!loaderT0) loaderT0 = Date.now();
        else if (Date.now() - loaderT0 > 25000 && typeof showLibError === "function") {
          showLibError(window.__BADI_LANG__ === "ar"
            ? "تحميل مكتبة الشارت تأخر أكثر من اللازم — تحقق من الاتصال ثم أعد المحاولة"
            : "The chart library is taking too long — check the connection and retry");
        }
      } else { loaderT0 = 0; }
    } catch (_) {}
  }

  /* localStorage quota: a full disk must never kill a save round-trip */
  function guardStorage() {
    try {
      var _save = window.saveFiles;
      if (typeof _save !== "function" || _save.__badiGuarded) return;
      var guarded = function (a, b) {
        try { return _save(a, b); }
        catch (e) {
          if (!SAVE_ERR_SHOWN) {
            SAVE_ERR_SHOWN = true;
            try {
              log("err", window.__BADI_LANG__ === "ar"
                ? "تعذر الحفظ المحلي (المساحة ممتلئة؟) — التطبيق يكمل العمل وسيحاول مرة أخرى"
                : "Local save failed (storage full?) — the app keeps running and will retry");
            } catch (_) {}
          }
          try { console.warn("[BadiHealth] saveFiles failed:", e); } catch (_) {}
          return null;
        }
      };
      guarded.__badiGuarded = true;
      window.saveFiles = guarded;
    } catch (_) {}
  }

  function trim() {
    /* called by __badiPerf when the heap runs high — free what the page owns */
    try { if (window.__badiGuard) { var f = window.__badiGuard.faults(); if (f.length > 20) f.length = 20; } } catch (_) {}
    loaderT0 = 0;
  }
  function bootDone() {
    try { console.log("BADIBOOT health online " + (Date.now() - bootAt) + "ms after open"); } catch (_) {}
  }
  function report() {
    var lines = ["— BadiCharts diagnostics —"];
    try { if (window.__badiPerf) { var p = window.__badiPerf.probe(); lines.push("probe: " + JSON.stringify(p) + " tier=" + window.__badiPerf.tier() + " fps=" + window.__badiPerf.fps()); } } catch (_) {}
    try { if (window.__badiGuard) { var s = window.__badiGuard.stats(); lines.push("guard: " + JSON.stringify(s)); var fl = window.__badiGuard.faults(); for (var i = 0; i < Math.min(5, fl.length); i++) lines.push("  fault ×" + fl[i].n + " " + fl[i].k); } } catch (_) {}
    try {
      var m = performance.memory;
      if (m) lines.push("heap: " + (m.usedJSHeapSize / 1048576).toFixed(1) + "MB / " + (m.jsHeapSizeLimit / 1048576).toFixed(0) + "MB");
    } catch (_) {}
    try { lines.push("seq: " + JSON.stringify((window.__badiSeq.marks() || []).map(function (x) { return x.id + (x.err ? "!" : ""); }))); } catch (_) {}
    for (var i = 0; i < lines.length; i++) console.log(lines[i]);
    return lines.join("\n");
  }
  function install() {
    if (window.__badiHealthInstalled) return;
    window.__badiHealthInstalled = true;
    __badiGuard.every(heartbeat, 8000, "health-beat");
    guardStorage();
    document.addEventListener("visibilitychange", function () {
      try { if (!document.hidden) heartbeat(); } catch (_) {}
    });
    window.addEventListener("beforeunload", function () {
      try { if (typeof saveFiles === "function" && typeof files !== "undefined") saveFiles(files); } catch (_) {}
    });
    /* the diagnostics shortcut: Ctrl+Shift+D in the page prints the report */
    window.addEventListener("keydown", function (ev) {
      try {
        if (ev && ev.ctrlKey && ev.shiftKey && (ev.key === "D" || ev.key === "d")) report();
      } catch (_) {}
    });
  }
  return { install: install, trim: trim, report: report, bootDone: bootDone };
})();

/* ── install order: shield → governor → health; the sequencer starts in boot() ── */
try { window.__badiGuard.install(); } catch (e) { try { console.warn("guard install failed", e); } catch (_) {} }
try { window.__badiPerf.install(); } catch (e) { try { console.warn("perf install failed", e); } catch (_) {} }
try { window.__badiHealth.install(); } catch (e) { try { console.warn("health install failed", e); } catch (_) {} }


/* ── resilience extras — __badiNet (connectivity toasts + CDN probe),
   badiLibRetry (retries a failed library tag twice), trimSignalDom (keeps the
   newest 220 signal cards). The editor engine was already lazy (ensureMonaco
   refuses to run while the editor pane is closed) ── */

/* ── 5 ── __badiNet — the connectivity watchdog ───────────────────────────── */
window.__badiNet = (function () {
  var toldOnline = false, toldOffline = false, probing = false, lastProbe = 0;
  function say(kind, ar, en) {
    try { log(kind, window.__BADI_LANG__ === "ar" ? ar : en); } catch (_) {}
  }
  function sync() {
    var on = navigator.onLine !== false;
    if (on && toldOffline) {
      toldOffline = false;
      say("ok", "عاد الاتصال — التطبيق يستأنف تلقائيًا", "Back online — the app resumes by itself");
      try { if (typeof forceRecalc === "function") forceRecalc(); } catch (_) {}
    } else if (on && !toldOnline) {
      toldOnline = true;
    } else if (!on && !toldOffline) {
      toldOffline = true;
      say("err", "انقطع الاتصال — التطبيق يتابع محليًا ويعود تلقائيًا", "Connection lost — the app keeps working locally and resumes by itself");
    }
    return on;
  }
  /* when the feed is quiet for 45s while «online», ask the CDN directly:
     reachable → the feed is the slow one; unreachable → say so, once */
  function probeFeed() {
    var lastPush = window.__badiLastPush || 0;
    if (!lastPush || document.hidden || Date.now() - lastPush < 45000) return;
    if (probing || Date.now() - lastProbe < 120000) return;
    probing = true; lastProbe = Date.now();
    try {
      var x = new XMLHttpRequest();
      x.open("HEAD", "https://cdn.jsdelivr.net/gh/salahbadi19/BADI-CHARTS-V2@v2.38.2/chart-webgl.js", true);
      x.timeout = 8000;
      x.onload = function () {
        probing = false;
        say("info",
            "الاتصال بالإنترنت سليم — تدفق الشموع هو المتأخر، والتطبيق يراقبه",
            "The internet is fine — the candle feed is the slow side; the app is watching it");
      };
      x.onerror = function () {
        probing = false;
        say("err",
            "يبدو أن الاتصال بالإنترنت متقطع — ستتعافى الشموع تلقائيًا عند عوده",
            "The internet looks flaky — the candles will recover on their own when it returns");
      };
      x.ontimeout = function () { probing = false; };
      x.send();
    } catch (_) { probing = false; }
  }
  function install() {
    window.addEventListener("online", sync);
    window.addEventListener("offline", sync);
    sync();
    __badiGuard.every(function () { sync(); probeFeed(); }, 15000, "net-watch");
  }
  return { install: install, isOnline: function () { return navigator.onLine !== false; } };
})();

/* ── 6 ── badiLibRetry — the library tag retries itself before giving up ──── */
(function () {
  var TRIES = 2, tried = 0, done = false;
  function bail(msg) {
    done = true;
    try {
      if (typeof showLibError === "function") showLibError(msg);
      else log("err", msg);
    } catch (_) {}
  }
  function retry() {
    if (done || window.BadiCharts || tried >= TRIES) {
      if (!window.BadiCharts && !done) {
        bail(window.__BADI_LANG__ === "ar"
          ? "تعذر تحميل مكتبة الشارت بعد عدة محاولات — تحقق من الاتصال ثم أعد المحاولة"
          : "The chart library could not be loaded after retries — check the connection and try again");
      }
      return;
    }
    tried++;
    try {
      log("info", window.__BADI_LANG__ === "ar"
        ? "إعادة محاولة تحميل مكتبة الشارت تلقائيًا (المحاولة " + tried + " من " + TRIES + ")"
        : "Retrying the chart library automatically (try " + tried + " of " + TRIES + ")");
    } catch (_) {}
    var s = document.createElement("script");
    s.src = "https://cdn.jsdelivr.net/gh/salahbadi19/BADI-CHARTS-V2@v2.38.2/chart-webgl.js?v=" + Date.now();
    s.async = true;
    s.onload = function () {
      if (window.BadiCharts) {
        done = true;
        try { log("ok", window.__BADI_LANG__ === "ar"
          ? "حُمِّلت مكتبة الشارت بعد إعادة المحاولة — يُكمل التطبيق الإقلاع"
          : "The chart library loaded after a retry — the app continues its boot"); } catch (_) {}
        try { if (typeof initPanes === "function" && window.__BADI_BOOT_PANES_DONE !== true) initPanes(); } catch (_) {}
      } else { retry(); }
    };
    s.onerror = function () { retry(); };
    document.head.appendChild(s);
  }
  /* armed by the sequencer's charts stage: if the tag never fired, retry */
  window.__badiLibRetryArm = function () {
    __badiGuard.soon(function () { if (!window.BadiCharts) retry(); }, 1200, "lib-retry");
  };
})();

/* ── 7 ── trimSignalDom — the signals pane stays bounded ──────────────────── */
(function () {
  var MAX_CARDS = 220;
  function trim() {
    try {
      var list = document.getElementById("sigList");
      if (!list) return;
      var kids = list.children;
      if (kids.length <= MAX_CARDS) return;
      var drop = kids.length - MAX_CARDS;
      for (var i = 0; i < drop; i++) {
        list.removeChild(kids[0]);          /* oldest first — the newest stay visible */
      }
      try { console.log("BADIBOOT trimmed signal cards to " + MAX_CARDS); } catch (_) {}
    } catch (_) {}
  }
  window.__badiTrimSignalDom = trim;
  __badiGuard.every(trim, 60000, "sig-trim");
})();

/* install the extras — the sequencer's charts stage arms the library retry */
try { if (window.__badiNet) window.__badiNet.install(); } catch (e) { try { console.warn("net install failed", e); } catch (_) {} }


/* ═══ the sequenced boot — one stage at a time, real gaps, device-tier tuned ═══ */
function boot() {
  __badiSeq.start([
    { id: "skeleton", gap: 0, critical: true, fn: function () {
      buildStatic();
    }},
    { id: "board", gap: 80, fn: function () {
      BOARD = buildBoard();
      CUR_ASSET = String(((window.__BADI_BOOT_FILES || {}).market || {}).asset || (BOARD[0] && BOARD[0].name) || "");
      renderAssets();
      renderSignals();
      renderSigSound();
    }},
    { id: "state", gap: 80, fn: function () {
      loadState();
      loadChartColors();   /* Load saved chart colors (user request) */
      loadMyTools();       /* v3.0.39: قائمة «أدواتي» — يملؤها المالك من المحرر فقط */
    }},
    { id: "editor", gap: 90, fn: function () {
      badiSend("rescan", "1");   /* Scan the BadiCharts folder at boot */
      renderAll();
      renderEdToggle();
      applyEdW();
      bindEvents();
      startStatusBar();
    }},
    { id: "charts", gap: 120, critical: true, fn: function () {
      if (window.BadiCharts) {
        try { initPanes(); window.__BADI_BOOT_PANES_DONE = true; }
        catch (e) { showLibError("Error initializing the chart: " + ((e && e.message) || e)); }
      } else {
        showLibError("Failed to load the chart library — check your internet connection and try again.");
        try { if (window.__badiLibRetryArm) window.__badiLibRetryArm(); } catch (_) {}
      }
    }},
    { id: "colors", gap: 150, fn: function () {
      /* saved chart colors apply after the panes initialize (was a fixed setTimeout) */
      applyChartColors();
    }},
    { id: "live", gap: 60, fn: function () {
      liveTick();
      /* the live mirror tick follows the device tier — guarded, never floods */
      __badiGuard.every(liveTick, __badiPerf.levers().liveTickMs, "live-tick");
    }}
  ]);
}

document.addEventListener("DOMContentLoaded", boot);
</script>
</body>
</html>
'''


BRIDGE_PRE = r"""<script>
/* BadiCharts Studio — desktop bridge (pre) */
window.__BADI_EMBEDDED = true;
window.__BADI_BOOT_FILES = __BOOT_JSON__;
window.__BADI_APP_THEME__ = __THEME_JSON__;
window.__badiThemeKit = (function () {
  function rgba(hex, a) {
    var h = String(hex || "").replace("#", "");
    if (h.length === 3) h = h[0] + h[0] + h[1] + h[1] + h[2] + h[2];
    var n = parseInt(h, 16) || 0;
    return "rgba(" + ((n >> 16) & 255) + "," + ((n >> 8) & 255) + "," + (n & 255) + "," + a + ")";
  }
  /* Web page colors ← desktop app colors (they follow them and change together directly) */
  function applyVars(t) {
    if (!t || !t.c) return;
    var s = document.documentElement.style, c = t.c;
    s.setProperty("--bg", c.bg);
    s.setProperty("--panel", c.side);
    s.setProperty("--panel2", c.card);
    s.setProperty("--panel3", c.card);
    s.setProperty("--border", c.border);
    s.setProperty("--border2", c.border);
    s.setProperty("--text", c.fg);
    s.setProperty("--accent", c.accent);
    s.setProperty("--accent-h", c.g1);
    s.setProperty("--accent-t", c.g1);
    s.setProperty("--acc-soft", rgba(c.accent, 0.12));
    s.setProperty("--acc-bd", rgba(c.accent, 0.5));
    s.setProperty("--violet", c.g2);
    s.setProperty("--ok", c.good);
    s.setProperty("--err", c.bad);
    /* The scrollbar adapts to the theme: near-black on dark and near-white on light (user request) */
    s.setProperty("--sbar", t.dark ? "#2e333c" : "#ccd4df");
    s.setProperty("--sbar-h", t.dark ? "#454b56" : "#aeb9c8");
    if (t.dark) {
      s.setProperty("--t-bright", "#e4e4e7");
      s.setProperty("--t-mid", "#a1a1aa");
      s.setProperty("--t-dim", "#71717a");
      s.setProperty("--t-dim2", "#52525b");
      s.setProperty("--t-dim3", "#3f3f46");
      s.setProperty("--btn-bg", "#1e222d");
      s.setProperty("--ok-soft", "rgba(34,197,94,0.25)");
    } else {
      s.setProperty("--t-bright", "#18181b");
      s.setProperty("--t-mid", "#44536b");
      s.setProperty("--t-dim", "#5b6b80");
      s.setProperty("--t-dim2", "#6b7a90");
      s.setProperty("--t-dim3", "#a8b3c4");
      s.setProperty("--btn-bg", c.hover);
      s.setProperty("--ok-soft", "rgba(22,163,74,0.18)");
    }
    try { document.documentElement.style.colorScheme = t.dark ? "dark" : "light"; } catch (e) {}
    var m = document.querySelector('meta[name="color-scheme"]');
    if (m) m.setAttribute("content", t.dark ? "dark" : "light");
  }
  /* Chart theme map (BADI-CHARTS setTheme) from the app colors */
  function chartTheme(t) {
    if (!t || !t.c) return null;
    var c = t.c, dark = !!t.dark;
    return {
      bg: c.bg, panelBg: c.card, toolbarBg: c.card, toolbarBorder: c.border,
      grid: c.border, gridStrong: c.border, axis: c.border,
      axisBg: c.card, axisBorder: c.border, axisText: c.sub,
      text: c.fg, textDim: c.sub, textBright: c.fg, textFade: c.sub,
      bull: c.good, bear: c.bad, bullVol: rgba(c.good, 0.5), bearVol: rgba(c.bad, 0.5),
      accent: c.accent, crosshair: c.sub, crosshairLabel: dark ? "#26262b" : "#e6ebf4",
      ma1: c.accent, ma2: c.g1, ma3: c.g2,
      bollingerMid: c.g1, bollingerBand: rgba(c.g2, 0.35),
      rsi: c.g2, rsiOver: c.bad, rsiUnder: c.good,
      macd: c.accent, macdSignal: c.g1, macdHistBull: rgba(c.good, 0.5), macdHistBear: rgba(c.bad, 0.5),
      drawing: c.accent, drawingActive: c.g1,
      buttonBg: c.card, buttonHover: c.hover, buttonText: c.fg,
      currentPriceBull: c.good, currentPriceBear: c.bad
    };
  }
  /* Monaco theme from the app colors */
  function monTheme(t) {
    if (!t || !t.c) return null;
    var c = t.c, dark = !!t.dark;
    var bg = c.card, fg = dark ? "#e6e9ef" : "#1f2733";
    return {
      base: dark ? "vs-dark" : "vs", inherit: true,
      rules: [
        { token: "comment", foreground: dark ? "6b7280" : "8a94a6", fontStyle: "italic" },
        { token: "keyword", foreground: String(c.g1 || "#38bdf8").slice(1) },
        { token: "number", foreground: String(c.accent || "#3b8bff").slice(1) },
        { token: "string", foreground: dark ? "a5d6a7" : "0f7b3f" },
        { token: "type.identifier", foreground: String(c.g2 || "#3b6cf5").slice(1) },
        { token: "delimiter", foreground: fg.slice(1) }
      ],
      colors: {
        "editor.background": bg,
        "editor.foreground": fg,
        "editorLineNumber.foreground": dark ? "#3f4654" : "#a8b3c4",
        "editorLineNumber.activeForeground": "#" + String(c.g1 || "#38bdf8").slice(1),
        "editor.selectionBackground": String(c.accent || "#3b8bff") + (dark ? "55" : "30"),
        "editor.lineHighlightBackground": c.hover || (dark ? "#151518" : "#eaeff8"),
        "editorCursor.foreground": "#" + String(c.g1 || "#38bdf8").slice(1),
        "editorIndentGuide.background1": c.border,
        "editorGutter.background": bg
      }
    };
  }
  return { rgba: rgba, applyVars: applyVars, chartTheme: chartTheme, monTheme: monTheme };
})();
(function () { try {
  document.documentElement.classList.add("embedded");
  if (window.__badiThemeKit) window.__badiThemeKit.applyVars(window.__BADI_APP_THEME__);
  /* The chart wears the app colors from the very first frame (user request): the chart theme is
     derived here from the app theme so every pane is born with it — and it keeps following every
     dark/light switch live through applyAppTheme. Nothing chart-color related is stored anymore. */
  if (window.__badiThemeKit) {
    var _ct0 = window.__badiThemeKit.chartTheme(window.__BADI_APP_THEME__);
    if (_ct0) window.__BADI_CHART_THEME__ = _ct0;
  }
} catch (e) {} })();
</script>
<style>#indBtn{display:none!important}
html.embedded #indBtn{display:inline-flex!important;align-items:center}
html.embedded .modal-opts{grid-template-columns:repeat(2,1fr)}
</style>"""


BRIDGE_POST = r"""<script>
/* ═══════════════ BadiCharts Studio — desktop bridge (post) ═══════════════
   connects the HTML page (BADI-CHARTS v2.38.2 chart + Monaco editor) to the Python engine:
   • candles are pushed from Python (setCandles / pushTick) instead of local simulation
   • Python indicators are drawn through pyMeta / setPy
   • user files sync with the app through BADI::files
   • indicator signals (signal) are sent to Python through BADI::signal
   • the chart screenshot is sent through BADI::shot on demand
   • the app theme (dark/light) is applied to the page immediately via setTheme
   ════════════════════════════════════════════════════════════════════════ */
(function () {
"use strict";
/* v2.22.0 إصلاح: تعريض حالة السوق على window — التعريفان مرفوعان داخل الـ IIFE
   فالإسناد قبل أي عودة مبكرة يجعل مفتوح/مغلق حقيقيين في قائمة العملات، في
   التطبيق المدمج وفي صفحة الويب المستقلة، بدل الاحتياطي «مفتوح» الأعمى */
window.badiMarketOpen = badiMarketOpen;
window.badiMarketInfo = badiMarketInfo;
if (!window.__BADI_EMBEDDED) return;
var BOOT = window.__BADI_BOOT_FILES || {};
var SIG_DEFS = [];
var SIG_SEEN = {};
var PY = {};
var PY_STARTED = {};
/* BADI: encrypted indicators loaded internally — the code never enters the file list or the editor */
var HID_IND = {};

function send(cmd, obj) {
  try { console.log("BADI::" + cmd + " " + (typeof obj === "string" ? obj : JSON.stringify(obj))); } catch (e) {}
}
/* The studio page (main page script) reports to the desktop through this gateway:
   removing a currency from the strip (×) and switching the currency by clicking a chip */
window.__badiSend = send;
function reportFiles() {
  try {
    var full = JSON.stringify({ v: 1, files: files });
    var CH = 14000;
    if (full.length <= CH) { send("files", full); return; }
    var n = Math.ceil(full.length / CH);
    for (var i = 0; i < n; i++)
      console.log("BADI::files~" + (i + 1) + "/" + n + " " + full.substr(i * CH, CH));
  } catch (e) {}
}

/* ---- Candles in dual format: {t,o,h,l,c,v} ↔ {time,open,high,low,close,volume} ---- */
function norm1(c) {
  if (!c) return c;
  if (c.time !== undefined && c.close !== undefined) {
    if (c.t === undefined) c.t = c.time;
    if (c.o === undefined) c.o = c.open;
    if (c.h === undefined) c.h = c.high;
    if (c.l === undefined) c.l = c.low;
    if (c.c === undefined) c.c = c.close;
    return c;
  }
  return { time: c.t, open: c.o, high: c.h, low: c.l, close: c.c, volume: c.v || 0,
           t: c.t, o: c.o, h: c.h, l: c.l, c: c.c };
}
function normArr(a) {
  var out = [];
  for (var i = 0; i < a.length; i++) out.push(norm1(Object.assign({}, a[i])));
  return out;
}
/* ═══ v3.0.44 — مضاد الرمش: نافذة العرض لا ترجع للخلف (طبقة العرض فقط) ═══
   بلاغ المالك: «الشموع تضهر وتختفي … تضهر ثانية تختفي ثانية». القياس على
   المحرك: مخزن الشموع يعيد بناء نفس النافذة دوريًا، وأثناء البناء يقرأ البولر
   لقطة أقصر بنفس طرفي النافذة (شموع الوسط ناقصة) أو لقطة أقدم — حارس الجسر
   v3.0.24 يُسقط الأقدم حصرًا فتمر الأقصر إلى الصفحة: setCandles يرسمها فتُمحى
   شموع كانت مرسومة ثم تعود بالدفعة التالية = رمش كل نبضة. الحارس هنا في
   الصفحة فقط — لا لمس للسرفر ولا للمخازن ولا لمسار التحميل إطلاقًا:
     1) لقطة أقدم (طرفها الأخير أصغر من المطبَّق) → إهمال (نفس مبدأ v3.0.24).
     2) نفس الطرف الأخير + أقصر + الرأس ليس أحدث → إهمال (رمش البناء).
        الرأس الأحدث مع الأقصر = تغيير عمق حقيقي (نافذة أقصر تبدأ لاحقًا) → تُرسم.
     3) فارغة واللوحة فيها شموع → إهمال (لا فلاش فارغ offline؛ والمحو المقصود
        بعد تغيير العمق/التبديل يغطيه الغالق الأسود لأنه يُدفع مع count<1 فقط،
        وإعادة الملء تصل دفعات نمو فتُرسم فورًا).
     4) عملة/فريم مختلف → تُرسم بالعرض الافتراضي (سلوك التبديل كما هو).
     5) أحدث أو أطول بنفس العملة → تُرسم بـ keepView — إعادة الدفع لا تسرق
        تكبير المستخدم ولا مكانه («الشارت لا يبقى في مكانه» بلاغ سابق).
   أول رسم للوحة يبقى بالعرض الافتراضي حرفيًا كما كان. */
function badiWinKey(pr) {
  /* CUR_ASSET معرفة بـ let في سكربت الصفحة — تُقرأ بالاسم المجرّد (ليست على window) */
  try {
    var cur = (typeof CUR_ASSET !== "undefined" && CUR_ASSET) ? CUR_ASSET : (pr.asset || "");
    return String(cur) + "|" + String(pr.tf || "");
  } catch (e) { return String(pr.asset || "") + "|" + String(pr.tf || ""); }
}
function badiStableWin(pr, a, live) {
  var out = { apply: true, keepView: !!live };
  try {
    var key = badiWinKey(pr);
    var lw = pr.__badiWin;                     /* آخر نافذة مُطبَّقة على هذه اللوحة */
    if (!a.length) {
      if (!lw || lw.key !== key) { pr.__badiWin = { key: key, head: 0, tail: 0, n: 0 }; out.keepView = false; return out; }
      out.apply = false; return out;           /* لوحة فيها شموع — لا محو بدفعة فارغة */
    }
    var head = a[0].time, tail = a[a.length - 1].time;
    if (!lw || lw.key !== key) { pr.__badiWin = { key: key, head: head, tail: tail, n: a.length }; out.keepView = false; return out; }
    if (tail < lw.tail) { out.apply = false; return out; }                                        /* أقدم — لا رجوع */
    if (tail === lw.tail && a.length < lw.n && !(head > lw.head)) { out.apply = false; return out; } /* رمش البناء */
    pr.__badiWin = { key: key, head: head, tail: tail, n: a.length };
    out.keepView = true;
    return out;
  } catch (e) { return out; }
}
/* ═══ v3.0.45 — عقد المالك: «عندما يتم ارسال الشموع الى الشارت لا يتم لمسهم
   مرة اخرى اطلاقا … عندما يتم سد الثغرات وترسل الشموع يجب ان تحدث الشمعة
   الحالية دون [أن يتم] تحديث الشارت» ═══
   __badiApplyTail(pr, a): إلحاق الجديد فقط + تحديث الشمعة الحالية — بلا
   setData إطلاقًا. الشموع المرسومة سابقًا لا تُلمس (قيمها كما رُسمت أول مرة:
   الفتح مثبت، القمة/القاع لا يتراجعان — نفس قيود pushTick v3.0.23)، واللحاق
   عبر chart.update لكل شمعة جديدة (المكتبة تلحق بالزمن الأحدث وتحدّث المطابق
   دون إعادة رسم النافذة). لقطة أقدم من آخر شمعة مرسومة تُهمَل كليًا (لا رجوع
   للخلف — نفس مبدأ حارس v3.0.24)، والدفعة الفارغة تُهمَل (لا محو).
   تعيد true إذا حُدِّثت اللوحة عبر الإلحاق. */
function __badiApplyTail(pr, a) {
  try {
    if (!pr || !pr.chart || typeof pr.chart.update !== "function") return false;
    if (!a || !a.length) return false;                 /* دفعة فارغة — لا محو */
    var arr = pr.dataArr;
    if (!arr || !arr.length) return false;             /* لا شيء مرسوم بعد — المسار الكامل يتكفل */
    var last = arr[arr.length - 1];
    var tailT = a[a.length - 1].time;
    if (tailT === undefined || tailT === null) return false;
    if (tailT < last.time) return true;                /* لقطة أقدم — إهمال كليًا */
    var start = 0;
    while (start < a.length && a[start].time <= last.time) start++;
    if (start > 0 && a[start - 1].time === last.time) {
      /* الشمعة الحالية (نفس الزمن): تُحدَّث فقط — الفتح مثبت كما رُسم،
         القمة/القاع لا يتراجعان، والإغلاق/الجديد من الدفعة (سد الثغرات
         لا يعيد رسم الشارت — تحديث شمعة واحدة عبر update) */
      var k = Object.assign({}, a[start - 1]);
      k.o = k.open = (last.o !== undefined && last.o !== null) ? last.o : k.o;
      k.h = k.high = Math.max(k.h, last.h !== undefined ? last.h : -Infinity);
      k.l = k.low  = Math.min(k.l, last.l !== undefined ? last.l : Infinity);
      arr[arr.length - 1] = k;
      pr.chart.update(k);
    }
    for (var i = start; i < a.length; i++) {
      var nk = a[i];
      arr.push(nk);
      pr.chart.update(nk);                             /* إلحاق — القديم لم يُلمس */
    }
    if (arr.length > 2400) arr.splice(0, arr.length - 2000);   /* سقف المرآة نفسه (pushTick v3.0.20) */
    var lw = pr.__badiWin;
    if (lw) { lw.tail = Math.max(lw.tail, tailT); lw.n = Math.max(lw.n, arr.length); }
    if (window.__badiUpdateEmpty) window.__badiUpdateEmpty(pr);
    if (!window.__sigRaf) window.__sigRaf = requestAnimationFrame(function () {
      window.__sigRaf = 0; runSignals();
    });
    return true;
  } catch (e) { return false; }
}
function forceRecalc() {
  try {
    var pr = window.__badiPrimary ? window.__badiPrimary() : null;
    if (pr && pr.dataArr && pr.dataArr.length && pr.chart) {
      pr.chart.update(Object.assign({}, pr.dataArr[pr.dataArr.length - 1]));   // a copy — chart.update may mutate the object
    }
  } catch (e) {}
}
/* ═══ v3.0.72 — signal-engine isolation: 3 straight faults bench ONE indicator
   for the session; the hidden tab sleeps the scanner ═══ */
var __badiStrikes = {};      /* id -> consecutive fault count                */
var __badiBenched = {};      /* id -> true — benched for this session        */
var __badiBenchTold = {};    /* id -> the one-time notice already shown      */
window.__badiLastPush = 0;   /* the page's health heartbeat watches this     */
window.__BADI_SIG_TRIM = function () {
  /* memory trim hook — called by the page's __badiPerf when the heap runs high */
  try { var k = Object.keys(__badiStrikes); if (k.length > 200) __badiStrikes = {}; } catch (e) {}
  try { if (typeof SIG_SEEN === "object" && SIG_SEEN && Object.keys(SIG_SEEN).length > 2000) SIG_SEEN = {}; } catch (e) {}
};
function __badiSigBench(id, name, why) {
  /* returns true when the caller must SKIP this indicator */
  if (__badiBenched[id]) return true;
  __badiStrikes[id] = (__badiStrikes[id] || 0) + 1;
  if (__badiStrikes[id] >= 3) {
    __badiBenched[id] = true;
    if (!__badiBenchTold[id]) {
      __badiBenchTold[id] = 1;
      try {
        log("err", (window.__BADI_LANG__ === "ar"
          ? "أوقف التطبيق مؤقتًا المؤشر «" + String(name || id) + "» لأنه أحدث 3 أخطاء متتالية — باقي المؤشرات تعمل عاديًا"
          : "Indicator «" + String(name || id) + "» was benched after 3 straight errors — every other indicator keeps running"));
      } catch (e) {}
      try { console.warn("[SigEngine] benched", id, why); } catch (e) {}
    }
    return true;
  }
  return false;
}
function __badiSigOK(id) { return !__badiBenched[id]; }
function __badiSigPass(id) { try { delete __badiStrikes[id]; } catch (e) {} }

function runSignals() {
  if (!SIG_DEFS.length) return;
  var pr = window.__badiPrimary ? window.__badiPrimary() : null;
  var dd = pr ? pr.dataArr : null;
  if (!dd || !dd.length) return;
  /* v3.0.73 — signal pacing: the full indicator batch no longer rides every
     data push; one full pass at most every sigPassMs (250/500/800 by device
     tier), a trailing pass catches the last push so nothing is lost */
  var __now = Date.now();
  var __L = (window.__badiPerf && window.__badiPerf.levers) ? window.__badiPerf.levers() : null;
  var __minMs = (__L && __L.sigPassMs) || 250;
  if (window.__badiSigLast && __now - window.__badiSigLast < __minMs) {
    if (!window.__badiSigTrail) {
      window.__badiSigTrail = setTimeout(function () {
        window.__badiSigTrail = 0; runSignals();
      }, __minMs - (__now - window.__badiSigLast) + 5);
    }
    return;
  }
  window.__badiSigLast = __now;
  if (Object.keys(SIG_SEEN).length > 4000) SIG_SEEN = {};   /* periodic cleanup of the dedup keys */
  /* v3.0.64 (أمر المالك: «المؤشرات التي تم اطفائها من ايقونة البطاقة التي على
     الشارت يجب ان تنطفئ على جميع النضام») — the ONE chart owns every indicator:
     no state on it = stopped/removed (⏻ or ×), visible=false = turned off from
     its card icon, and the icon-off map is the page's own copy of that truth.
     Any of the three means the indicator is OFF for the whole system — its
     calculate() and signal() do not run at all, so neither the local signal
     card nor Python's fireSignal/Telegram path ever sees it again. */
  var ch = (typeof aChart === "function") ? aChart() : (window.__badiPCH ? window.__badiPCH() : null);
  /* v3.0.73 — warm-up: the first passes after the first data run 3 indicators,
     then 6, then 9 (a trailing pass every 150ms) — the first calculate() of
     ALL indicators at once was a block right after login */
  var __warm = (window.__badiSigWarm || 0);
  var __lim = SIG_DEFS.length;
  if (__warm < 3) __lim = Math.min(__lim, 3 * (__warm + 1));
  for (var i = 0; i < __lim; i++) {
    var s = SIG_DEFS[i];
    if (!__badiSigOK(s.id)) continue;                /* v3.0.72: benched this session — skip silently */
    try {
      var st = ch && ch.indicatorStates && ch.indicatorStates.get ? ch.indicatorStates.get(s.id) : null;
      if (!st) continue;                                        /* not on the chart = stopped/deleted — off */
      if (st.visible === false) continue;                       /* hidden from its card icon — off */
      if (window.__badiIndVis && window.__badiIndVis[s.id] === false) continue;   /* icon-off map agrees */
      var v = s.def.calculate(dd, s.def.settings || {});
      var sig = s.def.signal(dd, v, s.def.settings || {});
      __badiSigPass(s.id);                          /* v3.0.72: a healthy round clears its strikes */
      if (sig && sig.dir) {
        /* chats = the chat ID comes from the indicator itself (user request) —
           stay = the card lifetime in MINUTES on the Signals page (owner request) */
        send("signal", { id: s.id, label: String(s.fileName || s.def.label || s.id),
                         dir: String(sig.dir), price: Number(sig.price || dd[dd.length - 1].close),
                         chats: String(sig.chats || ""), stay: Number(sig.stay || 0) });
        /* the same signal shows in the signals list left of the chart (no duplicate for the same candle) */
        try {
          if (window.__badiPushSignal) {
            var ck = String(s.id) + "|" + String(sig.dir) + "|" + String(dd[dd.length - 1].time);
            if (!SIG_SEEN[ck]) {
              SIG_SEEN[ck] = 1;
              var tfBtn = document.querySelector(".tf.on");
              var tfL = tfBtn && tfBtn.dataset ? tfBtn.dataset.tf : String(pr.tf || "");
              window.__badiPushSignal({ asset: String(pr.asset || ""),
                                        tf: String(tfL),
                                        dir: String(sig.dir), price: Number(sig.price || 0),
                                        indicator: String(s.fileName || s.def.label || s.id),
                                        durSec: Number(sig.stay > 0 ? Math.round(Number(sig.stay) * 60)
                                                       : Math.round((window.tfMs ? window.tfMs(tfL) : 60000) / 1000)),
                                        card: sig.card || null });
            }
          }
        } catch (e) {}
      }
    } catch (e) { __badiSigBench(s.id, s.fileName, e); }   /* v3.0.72: strike → bench after 3 */
  }
  window.__badiSigWarm = __warm + 1;
  if (__lim < SIG_DEFS.length && !window.__badiSigTrail) {
    window.__badiSigTrail = setTimeout(function () {
      window.__badiSigTrail = 0; runSignals();
    }, 150);
  }
}
function findFile(id) {
  for (var i = 0; i < files.length; i++) if (files[i].id === id) return files[i];
  return null;
}


/* ═══ Multi-currency signal scanner (user request) ═══
   the indicator declares its currency scope with the scope setting in settings:
   • scope: "added" → signals for the currencies added to the strip only
   • scope: "high"  → the currencies with the highest payout (settings.minPayout — they do not have to be added)
   • scope: "all"   → every currency if the user wants
   without it the indicator runs on the chart currency only, as usual. The scanner runs every 3 seconds
   on local simulation data per currency, and sends the signal to its card and the Telegram notifications. */
function scanScopeAssets(scope, minPay) {
  if (scope === "added") return addedNames().slice();
  var bd = (typeof BOARD !== "undefined" && BOARD) ? BOARD : [];
  var all = bd.map(function (x) { return x.name; });
  if (scope === "high") {
    var mp = Number(minPay || 85);
    var hi = bd.filter(function (x) { return Number(x.payout || 0) >= mp; }).map(function (x) { return x.name; });
    return hi.length ? hi : all;
  }
  return all;
}
function scanSignals() {
  if (!SIG_DEFS.length || typeof generateCandles !== "function") return;
  if (document.hidden) return;   /* v3.0.72: hidden tab → the scanner sleeps (the «reopen lag» cure) */
  /* قرار المالك: الإشارات لا تولد من شموع وهمية — في التطبيق يعمل الفحص على شموع السرفر الحقيقية
     فقط (عملة الرسم عبر runSignals؛ إشارات العملات الأخرى تحتاج شموعها الحقيقية محمَّلة) */
  if (window.__BADI_EMBEDDED) return;
  var pr = window.__badiPrimary ? window.__badiPrimary() : null;
  var tf = pr ? pr.tf : "1m";
  /* v3.0.64: an indicator off from its card icon (or off the chart) is off for the
     whole system — the multi-currency scanner skips it exactly like runSignals */
  var sch = (typeof aChart === "function") ? aChart() : (window.__badiPCH ? window.__badiPCH() : null);
  for (var i = 0; i < SIG_DEFS.length; i++) {
    var s = SIG_DEFS[i];
    try {
      var sst = sch && sch.indicatorStates && sch.indicatorStates.get ? sch.indicatorStates.get(s.id) : null;
      if (!sst) continue;
      if (sst.visible === false) continue;
      if (window.__badiIndVis && window.__badiIndVis[s.id] === false) continue;
    } catch (e) {}
    var scope = s.def && s.def.settings ? String(s.def.settings.scope || "") : "";
    if (scope !== "added" && scope !== "high" && scope !== "all") continue;
    var targets = scanScopeAssets(scope, s.def.settings.minPayout).slice(0, 40);
    for (var j = 0; j < targets.length; j++) {
      var nm = targets[j];
      if (pr && nm === pr.asset) continue;          /* the chart currency is covered by runSignals */
      try {
        var cd = generateCandles(assetCfg(nm), tf, 300);
        if (!cd || cd.length < 30) continue;
        var v = s.def.calculate(cd, s.def.settings || {});
        var sig = s.def.signal(cd, v, s.def.settings || {});
        if (!sig || !sig.dir) continue;
        var ck = "SCAN|" + nm + "|" + String(sig.dir) + "|" + String(cd[cd.length - 1].t);
        if (SIG_SEEN[ck]) continue;
        SIG_SEEN[ck] = 1;
        var px = Number(sig.price || cd[cd.length - 1].c);
        if (window.__badiPushSignal) {
          window.__badiPushSignal({ asset: nm, tf: String(tf), dir: String(sig.dir), price: px,
                                    indicator: String(s.fileName || s.def.label || s.id),
                                    durSec: Number(sig.stay > 0 ? Math.round(Number(sig.stay) * 60)
                                                   : Math.round((window.tfMs ? window.tfMs(tf) : 60000) / 1000)),
                                    card: sig.card || null });
        }
        send("signal", { id: s.id, label: String(s.fileName || s.def.label || s.id),
                         dir: String(sig.dir), price: px, asset: nm,
                         chats: String(sig.chats || ""), stay: Number(sig.stay || 0) });
      } catch (e) {}
    }
  }
}
/* v3.0.73: the scanner cadence follows the device tier (scannerMs) */
(function () {
  var ms = 3000;
  try { if (window.__badiPerf && window.__badiPerf.levers) ms = window.__badiPerf.levers().scannerMs || 3000; } catch (e) {}
  setInterval(function () { try { scanSignals(); } catch (e) {} }, ms);
})();

/* ---- BADI: the encrypted indicator runs internally only — user request ----
   the code is decrypted in Python memory with the app key then passed here directly:
   • it is never added to the file list, never opened in the editor and never saved anywhere
   • its card on the chart has no edit button (hide/settings/delete only)
   • its signals (signal) work like any other indicator through SIG_DEFS
   • it cannot reach app files — the danger scan runs in QuickJS before reaching here */
function loadHiddenIndicator(o) {
  try {
    var id = String((o && o.id) || "");
    var name = String((o && o.fileName) || "encrypted.js");
    if (!id || !o || !o.code) return;
    var ch = aChart();
    if (!ch) { log("err", name + ": the chart is not ready yet — open a pane and retry"); return; }
    /* Once per chart: intercept removeIndicator to clean up the removed indicator signals */
    if (!ch.__badiHidPatch) {
      ch.__badiHidPatch = true;
      ch.__badiOrigRem = ch.removeIndicator.bind(ch);     /* the original is kept on the chart itself */
      ch.removeIndicator = function (rid) {
        if (HID_IND[rid]) {
          SIG_DEFS = SIG_DEFS.filter(function (x) { return x.id !== rid; });
          delete HID_IND[rid];
        }
        return ch.__badiOrigRem(rid);
      };
    }
    var origRem = ch.__badiOrigRem;
    if (HID_IND[id]) {                    /* reloading the same indicator replaces the old copy */
      try { origRem(id); } catch (e) {}
      SIG_DEFS = SIG_DEFS.filter(function (x) { return x.id !== id; });
      delete HID_IND[id];
    }
    var r = compileScript(String(o.code), function () {});
    if (!r || r.error || !r.def) {
      log("err", name + ": " + ((r && r.error) || "invalid indicator code"));
      return;
    }
    if (typeof r.def.render !== "function" && typeof r.def.calculate === "function")
      r.def.render = defaultLineRender;
    var g = guardDef({ id: id, fileName: name }, r.def);
    ch.addIndicator(g, { icons: ["hide", "settings", "delete"] });   /* no edit button — the code never opens */
    HID_IND[id] = { fileName: name };
    if (typeof r.def.signal === "function")
      SIG_DEFS.push({ id: id, fileName: name, def: r.def });
    /* v3.0.64: fresh encrypted add — visible and alive system-wide; a stale pause
       from an earlier hide of this id is dropped */
    if (window.__badiNotifyIndVis) {
      try { window.__badiNotifyIndVis(ch, id); } catch (e) {}
    }
    log("ok", "🔒 " + name + " — encrypted indicator loaded (runs internally, code stays hidden)");
  } catch (e) {}
}
function pyRun(f) {
  f.enabled = true; f.onChart = true; scheduleSave(); renderTabs(); renderRunBtn();
  /* v3.0.89: نسخة القائمة المنطفاة (من إيقاف سابق أو من استعادة الإقلاع) تُعاد
     للحيازة هنا — ظاهرة ومحسوبة من جديد بمجرد وصول قيم المحرك */
  try {
    var pc = window.__badiPCH ? window.__badiPCH() : null;
    if (pc && PY[f.id] && pc.activeIndicators && pc.activeIndicators.has(f.id)) {
      PY[f.id].values = null; PY[f.id].range = null;
      pc.setIndicatorVisible(f.id, true);
      if (window.__badiNotifyIndVis) { try { window.__badiNotifyIndVis(pc, f.id); } catch (e) {} }
    }
  } catch (e) {}
  log("info", f.fileName + " — compiling in the Python engine…");
  send("runpy", { id: f.id, fileName: f.fileName, code: f.code });
}
function pyStop(f) {
  f.enabled = false; scheduleSave(); renderTabs(); renderRunBtn();
  /* v3.0.89 (أمر المالك: «منطفئين فقط»): إيقاف مؤشر بايثون يُبقيه مرصودًا في
     قائمة الشارت — مخفيًا وبلا حساب وإشارات؛ المحرك يتوقف والقيم تُصفَّر */
  try {
    var pc = window.__badiPCH ? window.__badiPCH() : null;
    if (pc && PY[f.id] && pc.activeIndicators && pc.activeIndicators.has(f.id)) {
      PY[f.id].values = null; PY[f.id].range = null;
      pc.setIndicatorVisible(f.id, false);
      if (window.__badiNotifyIndVis) { try { window.__badiNotifyIndVis(pc, f.id); } catch (e) {} }
    }
  } catch (e) {}
  log("info", "⏻ Stopped " + f.fileName + " — still listed on the chart (off)");
  send("stopy", { id: f.id });
}

/* ---- Patches applied before the page boots ---- */
var origLoadState = loadState;
loadState = function () {
  origLoadState();
  if (BOOT.files && BOOT.files.length) {
    /* v3.0.82: الإقلاع نظيف — enabled يُصفَّر مهما كان محفوظًا (أمر المالك) */
    /* v3.0.89: onChart يسافر مع الملف — من كان على الشارت الجلسة الماضية يعود
       مرصودًا في قائمة مؤشرات الشارت عند الإقلاع، منطفئًا ولا محذوفًا */
    files = BOOT.files.map(function (f) {
      return { id: f.id, fileName: f.fileName, kind: f.kind, code: f.code || "",
               enabled: false, onChart: f.onChart === true, createdAt: f.createdAt || Date.now() };
    });
    activeId = files.length ? files[0].id : null;
  }
};

var origApplyFile = applyFile;
applyFile = function (f, activate) {
  if (f && f.kind === "py") return false;
  var ok = origApplyFile(f, activate);
  try {
    SIG_DEFS = SIG_DEFS.filter(function (x) { return x.id !== f.id; });
    if (ok && f && f.kind === "indicator") {
      /* v3.0.89: المؤشر الذي يُشغَّل يُسجَّل على قائمة الشارت (يبقى فيها منطفئًا عند الإطفاء) */
      f.onChart = true;
      var r = compileScript(f.code, function () {});
      if (r.def && typeof r.def.signal === "function")
        SIG_DEFS.push({ id: f.id, fileName: f.fileName, def: r.def });
      /* v3.0.64: a fresh (re)run is ON for the whole system — report the live chart
         state right after the add so Python drops any pause left from an earlier
         hide of this id (hide → stop → run again must come back fully alive) */
      if (window.__badiNotifyIndVis) {
        try { window.__badiNotifyIndVis((typeof aChart === "function") ? aChart() : null, f.id); } catch (e) {}
      }
    }
  } catch (e) {}
  return ok;
};

var origRunFile = runFile;
runFile = function (id, activate) {
  var f = findFile(id);
  if (f && f.kind === "py") {
    if (!f.enabled || editedIds.has(f.id)) pyRun(f);
    return true;
  }
  return origRunFile(id, activate);
};

var origToggleFile = toggleFile;
toggleFile = function (id) {
  var f = findFile(id);
  if (f && f.kind === "py") {
    if (f.enabled) pyStop(f); else pyRun(f);
    return true;
  }
  return origToggleFile(id);
};

var origDeleteFile = deleteFile;
deleteFile = function (id) {
  var f = findFile(id);
  if (f && f.kind === "py") {
    if (!window.confirm("Permanently delete file " + f.fileName + "?")) return;
    if (f.enabled) send("stopy", { id: f.id });
    try { if (PY[id] && window.__badiPCH()) { window.__badiPCH().removeIndicator(id); delete PY[id]; } } catch (e) {}
    files = files.filter(function (x) { return x.id !== id; });
    if (activeId === id) activeId = files.length ? files[0].id : null;
    dirtyIds.delete(id); editedIds.delete(id); curCodeId = null;
    scheduleSave(); renderTabs(); renderEdBar(); renderCodeArea();
    log("info", "🗑 Deleted file " + f.fileName);
    return true;
  }
  return origDeleteFile(id);
};

var origEditorSetCode = editorSetCode;
editorSetCode = function (code, id) {
  origEditorSetCode(code, id);
  try {
    var f = activeFile();
    if (monacoReady && ed && f && window.monaco && ed.getModel())
      monaco.editor.setModelLanguage(ed.getModel(), f.kind === "py" ? "python" : "javascript");
  } catch (e) {}
};

var origScheduleSave = scheduleSave;
scheduleSave = function () { origScheduleSave(); reportFiles(); };

var origSaveNow = saveNow;
saveNow = function () { origSaveNow(); reportFiles(); };

var origRenderEdToggle = renderEdToggle;
renderEdToggle = function () { origRenderEdToggle(); send("editor", editorOpen ? "1" : "0"); };

/* loadData removed from the page — panel data is local for non-fed panels,
   and the fed panel (matching the engine asset) receives its candles via setCandles/pushTick */

var origBuildStatic = buildStatic;
buildStatic = function () {
  origBuildStatic();
  try {
    var mk = BOOT.market || null;
    if (mk && mk.tfs && mk.tfs.length) {
      document.getElementById("tfGroup").innerHTML = mk.tfs.map(function (t) {
        return '<button class="tf" data-tf="' + t + '">' + t + "</button>"; }).join("");
      document.querySelectorAll(".tf").forEach(function (b) {
        b.classList.toggle("on", b.dataset.tf === (mk.tf || "")); });
      /* Re-apply the frames collapse state after rebuilding the buttons (user request) */
      if (typeof applyTfCollapse === "function") applyTfCollapse();
      live = (mk.live === undefined) ? true : !!mk.live;
    }
    window.CUR_ASSET = String((mk && mk.asset) || "");
  } catch (e) {}
};
/* The second bar (web page): the timeframe is owned by the Python engine in desktop mode,
   and the Telegram bot/logout buttons moved to it from the app top bar.
   dark/light stays in the app top bar only — and the live feed always runs with no button (user request) */
(function wireToolbar() {
  function click(id, fn) { var el = document.getElementById(id); if (el) el.addEventListener("click", fn); }
  click("indBtn", function () { send("page", "1"); });
  var tg = document.getElementById("tfGroup");
  if (tg) tg.addEventListener("click", function (e) {
    var b = e.target.closest(".tf");
    /* The timeframe is managed by Python only for the engine-fed panel — other panels are local */
    var st = window.__badiPaneState ? window.__badiPaneState() : { active: 0, primary: 0 };
    if (b && st.active === st.primary) send("tf", b.dataset.tf);
  });
  click("webTg", function () { send("page", "2"); });
})();

window.addEventListener("beforeunload", function () { reportFiles(); });

/* ---- Unify the indicator environment (a protection layer for all code) ----
   the chart internal candles arrive with the long keys (close/high/low) only, while user code
   and old templates use the short ones (c/h/l) — and THEME in library v2.9.0 lacks
   good/bad/g1/g2/sub and does not provide barW. We wrap compileScript so that:
   1) calculate/signal receive candles carrying both key sets
   2) render receives an extended h helper (full THEME + barW) */
function patchIndicatorEnv() {
  if (window.__IND_ENV_PATCHED__) return;
  window.__IND_ENV_PATCHED__ = 1;
  try {
    var origCompile = compileScript;
    compileScript = function (code, logFn) {
      var r = origCompile(code, logFn);
      if (r && r.def) {
        ["calculate", "signal"].forEach(function (k) {
          var fn = r.def[k];
          if (typeof fn !== "function") return;
          r.def[k] = function (candles) {
            var a = arguments;
            if (candles) for (var i = 0; i < candles.length; i++) {
              var c = candles[i]; if (!c) continue;
              if (c.c === undefined && c.close !== undefined) {
                c.t = c.time; c.o = c.open; c.h = c.high; c.l = c.low; c.c = c.close; c.v = c.volume;
              }
              if (c.close === undefined && c.c !== undefined) {
                c.time = c.t; c.open = c.o; c.high = c.h; c.low = c.l; c.close = c.c; c.volume = c.v;
              }
            }
            return fn.apply(this, a);
          };
        });
        var rf = r.def.render;
        if (typeof rf === "function") {
          r.def.render = function (ctx, v, h, s) {
            try {
              var T = h.THEME || {};
              var app = (window.__BADI_APP_THEME__ && window.__BADI_APP_THEME__.c) || {};
              var h2 = Object.create(h);
              h2.THEME = Object.assign({}, T, {
                good: app.good || T.bull || "#22C55E",
                bad: app.bad || T.bear || "#EF4444",
                g1: app.g1 || "#14B8F5",
                g2: app.g2 || "#3B6CF5",
                sub: app.sub || T.textDim || "#8A9099"
              });
              if (h2.barW === undefined) h2.barW = h.barSpacing || 6;
              return rf.call(this, ctx, v, h2, s);
            } catch (e) { return rf.call(this, ctx, v, h, s); }
          };
        }
      }
      return r;
    };
  } catch (e) {}
}

/* ---- Extra helpers for the old library (stoch/atr) + the market API for indicators ---- */
function augmentIndicators() {
  try {
    window.Indicators = window.Indicators || {};
    /* ═══ Market API for indicators (user request) ═══
       a user-programmed indicator can obtain:
       • Indicators.market.info([pair])  → {name, payout, open, otc} — the payout + whether the market is open
       • Indicators.market.assets()       → every currency with its payout and market state
       • Indicators.market.added()        → only the currencies added to the strip
       • Indicators.market.current()      → the active chart currency right now
       market state: OTC and crypto are always open — forex is open Sunday 22:00 to Friday 22:00 UTC */
    window.Indicators.market = {
      info: badiMarketInfo,
      current: function () { return String((aPane() && aPane().asset) || CUR_ASSET || ""); },
      added: function () { return addedNames().slice(); },
      assets: function () {
        var bd = (typeof BOARD !== "undefined" && BOARD) ? BOARD : [];
        return bd.map(function (x) {
          /* v3.0.28: code = اسم النظام («كما هي في النظام وليس في الواجهة») —
             هو ما تُكتبه داخل المؤشر في Indicators.data()/request_candles()،
             والاسم المعروض يبقى للواجهة فقط */
          return { name: x.name, code: String(x.key || x.code || ""),
                   payout: Number(x.payout || 0), open: badiMarketOpen(x.name), otc: x.name.indexOf("OTC") >= 0 };
        });
      }
    };
    /* ═══ v3.0.28 — شموع عملات أخرى للمؤشرات (أمر المالك) ═══
       Indicators.data(symbols, opts) — طلب شموع عملات أخرى لكي تعمل بها:
         symbols : كود النظام لكل عملة («كما هي في النظام وليس في الواجهة»:
                   USDDZD_otc وليس USD/DZD OTC) — نص "A, B" أو مصفوفة؛ حتى 20 عملة.
         opts    : { tf: '5s'|'10s'|'15s'|'30s'|'1m'|'5m'|'10m'|'15m'|'30m'|'1H'|'4H'
                     (الافتراضي فريم الشارت الحالي),
                     count: عدد الشموع لكل عملة (1..200)، أو
                     days: عمق بالأيام الكسرية 0.01..30 (v3.0.38 — أمر المالك
                     «المؤشر يستطيع طلب الشموع»: نفس طريقة عدّاد الأيام في
                     بطاقة الإعدادات حرفيًا — يُحسب عدد الشموع من الأيام حسب
                     الفريم: 0.5 يوم على 1m = 720 شمعة، وتُقبل الفاصلة العادية
                     والعربية، وdays تُسبق count إذا كُتبت معًا) }
       القيمة المعادة: مصفوفة بطول قائمة العملات — كل عنصر إما مصفوفة شموع
       [{time,open,high,low,close,volume}] (أحدث شمعة أخيرًا) أو null وهي قيد
       الجلب. calculate() يُعاد نداؤه تلقائيًا مع كل تيك فتصل النتيجة في نداء
       لاحق بلا أي عمل إضافي منك.
       الجلب بالتسلسل حرفيًا (طلب واحد نشط ثم الذي بعده) وبنفس طريقة التطبيق
       حسب الفريم (on-demand نفسه / مخزن الدقيقة نفسه / نفس طابور الفريمات /
       طريقة 5S الخاصة) — count بحد 200 شمعة لكل عملة، وdays بحد 30 يومًا
       (43,000 شمعة) مثل بطاقة الإعدادات حرفيًا. الفشل (كود غير معروف مثلاً)
       يعيد null لمدة 30 ثانية ثم يُعاد المحاولة تلقائيًا. */
    window.__BADI_INDDATA = { cache: {}, queue: [], active: null, pending: {} };
    window.Indicators.data = function (symbols, opts) {
      try {
        opts = opts || {};
        /* قائمة العملات: نص مفصول بفواصل/فواصل منقوطة/أسطر أو مصفوفة — حتى 20 */
        var list = [];
        if (typeof symbols === "string") {
          symbols.split(/[,;\n]+/).forEach(function (s) {
            s = String(s || "").trim();
            if (s) list.push(s);
          });
        } else if (symbols && symbols.length) {
          for (var i = 0; i < symbols.length; i++) {
            var s2 = String(symbols[i] || "").trim();
            if (s2) list.push(s2);
          }
        }
        var seen = {}, uniq = [];
        for (var j = 0; j < list.length && uniq.length < 20; j++) {
          var k0 = list[j].toLowerCase();
          if (!seen[k0]) { seen[k0] = 1; uniq.push(list[j]); }
        }
        /* الفريم: فريمات التطبيق نفسها فقط — الافتراضي فريم الشارت الحالي */
        var tfL = String(opts.tf === undefined || opts.tf === null || opts.tf === "" ?
                         ((aPane() && aPane().tf) || "1m") : opts.tf).trim();
        var IND_TFS = { "5s": 5, "10s": 10, "15s": 15, "30s": 30, "1m": 60, "5m": 300,
                        "10m": 600, "15m": 900, "30m": 1800, "1h": 3600, "4h": 14400 };
        var tfSec = IND_TFS[tfL.toLowerCase()] || 60;
        /* عدد الشموع: count 1..200 — «اقصى عدد 200 شمعة لكل عملة».
           v3.0.38 (أمر المالك): الأيام الكسرية — days: 0.01..30 مثل عدّاد
           بطاقة الإعدادات حرفيًا: الشموع = أيام×86400÷ثواني الفريم بحد
           43,000 (days تُسبق count إذا كُتبت معًا، والفاصلة العادية/العربية
           تُقبل) — «المؤشر يستطيع طلب الشموع بتلك الطريقة». */
        var n;
        if (opts.days !== undefined && opts.days !== null && String(opts.days) !== "") {
          var dTxt = String(opts.days).trim().replace(/\u066b/g, ".").replace(/\u060c/g, ".").replace(",", ".");
          var dVal = parseFloat(dTxt);
          if (isNaN(dVal) || dVal <= 0) dVal = 0.01;
          dVal = Math.max(0.01, Math.min(30, dVal));
          n = Math.max(1, Math.min(43000, Math.round(dVal * 86400 / tfSec)));
        } else {
          n = Math.max(1, Math.min(200, Math.round(Number(opts.count) || 200)));
        }
        var D = window.__BADI_INDDATA, out = [], need = false, nowT = Date.now();
        for (var q = 0; q < uniq.length; q++) {
          var sym = uniq[q];
          var key = sym + "|" + tfSec + "|" + n;
          var c = D.cache[key];
          if (c && c.candles) { out.push(c.candles); continue; }
          if (c && c.err && nowT - c.at < 30000) { out.push(null); continue; }  /* فشل حديث — 30 ثانية */
          if (!D.pending[key] && D.active !== key && D.queue.indexOf(key) < 0) {
            D.pending[key] = 1;
            D.queue.push(key);
          }
          out.push(null);
          need = true;
        }
        /* المضخة: طلب واحد في الطريق — «عندما يجلب واحدة يذهب الى الاخرى» */
        if (!D.active && D.queue.length) {
          D.active = D.queue.shift();
          var parts = D.active.split("|");
          send("datareq", JSON.stringify({ key: D.active, sym: parts[0],
               tf: Number(parts[1]), n: Number(parts[2]) }));
        }
        if (need === false && !D.queue.length) D.pending = {};
        return out;
      } catch (e) { return null; }
    };
    if (!window.Indicators.stoch) window.Indicators.stoch = function (candles, p, sm) {
      var raw = new Array(candles.length).fill(null), i, j;
      for (i = p - 1; i < candles.length; i++) {
        var hh = -1e18, ll = 1e18;
        for (j = i - p + 1; j <= i; j++) { hh = Math.max(hh, candles[j].high); ll = Math.min(ll, candles[j].low); }
        raw[i] = hh === ll ? 50 : (candles[i].close - ll) / (hh - ll) * 100;
      }
      var k = new Array(raw.length).fill(null), d = new Array(raw.length).fill(null);
      for (i = 0; i < raw.length; i++) {
        if (raw[i] == null) continue;
        var seg = [], w;
        for (w = i; w >= 0 && w > i - sm; w--) { if (raw[w] == null) break; seg.push(raw[w]); }
        if (seg.length === sm) k[i] = seg.reduce(function (a, b) { return a + b; }, 0) / sm;
      }
      for (i = 0; i < k.length; i++) {
        if (k[i] == null) continue;
        var seg2 = [], w2;
        for (w2 = i; w2 >= 0 && w2 > i - sm; w2--) { if (raw[w2] == null) break; seg2.push(raw[w2]); }
        if (seg2.length === sm) d[i] = seg2.reduce(function (a, b) { return a + b; }, 0) / sm;
      }
      return { k: k, d: d };
    };
    if (!window.Indicators.atr) window.Indicators.atr = function (candles, p) {
      var tr = candles.map(function (c, i) {
        if (i === 0) return c.high - c.low;
        var pc = candles[i - 1].close;
        return Math.max(c.high - c.low, Math.abs(c.high - pc), Math.abs(c.low - pc));
      });
      return window.Indicators.ema(tr, p);
    };
    /* ═══ Chart screenshot from a script (user request) ═══
       Indicators.shot(opts) — the script controls WHAT it captures: the whole chart pane, one
       specific pane, or any region INSIDE the chart (x/y/w/h in canvas pixels) — and can send
       it straight to Telegram (send/caption/chats). It is never a forced full-app screenshot:
       no region is mandatory, the script decides.
       SECURITY (hard rule): the region is always clamped to the chart canvas bounds — a script
       can never capture the app window, the editor, the desktop or the full screen; asking for
       x:-500 or w:99999 simply crops to the chart. The picture goes only to the Telegram chats
       named by the script (or the bot settings chat) — nowhere else.
       returns the dataURL string ('' on failure) — with send:true the desktop pulls the image
       and posts it; Python-engine indicators keep attaching the chart shot to every signal. */
    window.Indicators.shot = function (opts) {
      try {
        opts = opts || {};
        var pn = (typeof opts.pane === "number") ? panes[Math.max(0, Math.min(panes.length - 1, opts.pane))] : (aPane() || panes[0]);
        if (!pn || !pn.cv) return "";
        var cv = pn.cv, ch = pn.chart || null, host = ch;
        var cw = cv.clientWidth || Math.round(cv.width / ((ch && ch.dpr) ? ch.dpr : 1)) || cv.width;
        var chh = cv.clientHeight || Math.round(cv.height / ((ch && ch.dpr) ? ch.dpr : 1)) || cv.height;
        if (cw < 20 || chh < 20) return "";
        /* region in CSS pixels — clamped inside the chart canvas, nothing outside it */
        var x = Math.max(0, Math.min(cw - 10, Number(opts.x) || 0));
        var y = Math.max(0, Math.min(chh - 10, Number(opts.y) || 0));
        var w = Math.max(20, Math.min(cw - x, Number(opts.w) || (cw - x)));
        var h = Math.max(20, Math.min(chh - y, Number(opts.h) || (chh - y)));
        /* indicator visibility control (user request): hide:[names] removes those indicators
           from the capture, show:[names] keeps ONLY those — everything restored right after */
        var hidden = [];
        if (host && host.indicatorStates && host.indicatorStates.forEach && typeof host.setIndicatorVisible === "function") {
          var want = function (list) { return (list || []).map(function (s) { return String(s || "").toLowerCase().replace(/\.(badi|js)$/i, "").trim(); }).filter(function (s) { return s; }); };
          var hideW = want(opts.hide), onlyW = (opts.show && opts.show.length) ? want(opts.show) : null;
          if (hideW.length || onlyW) {
            host.indicatorStates.forEach(function (st, id) {
              if (!st || st.visible === false) return;
              var pool = [String((st && st.def && st.def.label) || "")];
              try { var f = files.find(function (xx) { return xx.id === id; }); if (f && f.fileName) pool.push(String(f.fileName)); } catch (e) {}
              try { if (HID_IND[id] && HID_IND[id].fileName) pool.push(String(HID_IND[id].fileName)); } catch (e) {}
              pool = pool.map(function (s) { return String(s).toLowerCase().replace(/\.(badi|js)$/i, "").trim(); });
              var inList = function (list) { for (var i = 0; i < list.length; i++) if (pool.indexOf(list[i]) >= 0) return true; return false; };
              if (onlyW) { if (!inList(onlyW)) { try { host.setIndicatorVisible(id, false); hidden.push(id); } catch (e) {} } }
              else if (inList(hideW)) { try { host.setIndicatorVisible(id, false); hidden.push(id); } catch (e) {} }
            });
          }
        }
        /* candle width control (user request): a temporary barSpacing override for the capture —
           the chart zoom is put back exactly as it was right after the shot */
        var bsp0 = null;
        if (ch && Number(opts.candleW) > 0) {
          try { bsp0 = ch.barSpacing; ch.barSpacing = Math.max(1, Math.min(120, Number(opts.candleW))); } catch (e) { bsp0 = null; }
        }
        /* optional sharper capture: a temporary higher-resolution redraw, restored right after */
        var scale = Math.max(1, Math.min(3, Number(opts.scale) || 1));
        var d0 = (ch && typeof ch.dpr === "number" && ch.dpr > 0) ? ch.dpr : 1;
        if (ch && scale > 1) { try { ch.dpr = Math.min(3, d0 * scale); } catch (e) {} }
        if (ch && ch.render) { try { ch.render(performance.now()); } catch (e) {} }
        /* compose the region on an offscreen canvas (theme background behind transparent pixels) */
        var ratio = cv.width / Math.max(1, cv.clientWidth || cv.width);
        var ow = Math.round(w * ratio), oh = Math.round(h * ratio);
        var k2 = (ow * oh > 4000000) ? Math.sqrt(4000000 / (ow * oh)) : 1;   /* ~4MP cap */
        ow = Math.max(1, Math.round(ow * k2)); oh = Math.max(1, Math.round(oh * k2));
        var off = document.createElement("canvas");
        off.width = ow; off.height = oh;
        var cx = off.getContext("2d");
        cx.imageSmoothingEnabled = true; cx.imageSmoothingQuality = "high";
        try {
          var bgc = (cv.parentElement && getComputedStyle(cv.parentElement).backgroundColor) || "";
          cx.fillStyle = (bgc && bgc !== "transparent" && bgc !== "rgba(0, 0, 0, 0)") ? bgc : "#0b0e14";
          cx.fillRect(0, 0, ow, oh);
        } catch (e) {}
        cx.drawImage(window.__badiGLComposite(cv), Math.round(x * ratio), Math.round(y * ratio), Math.round(w * ratio), Math.round(h * ratio), 0, 0, ow, oh);
        /* restore everything in the same frame: resolution, candle width, indicator visibility */
        if (ch && scale > 1) { try { ch.dpr = d0; } catch (e) {} }
        if (ch && bsp0 !== null) { try { ch.barSpacing = bsp0; } catch (e) {} }
        hidden.forEach(function (id) { try { host.setIndicatorVisible(id, true); } catch (e) {} });
        if (ch && ch.render) { try { ch.render(performance.now()); } catch (e) {} }
        var fmt = (String(opts.format || "jpeg").toLowerCase() === "png") ? "image/png" : "image/jpeg";
        var url = "";
        try { url = off.toDataURL(fmt, Math.max(0.5, Math.min(1, Number(opts.quality) || 0.92))); } catch (e) {}
        if (!url) return "";
        /* send straight to Telegram? the image is parked and the desktop pulls it (large data
           travels through webCall — the safe path) — it lands only in the script chats, the
           caption travels ON the photo as ONE message, and nothing is ever written to disk */
        if (opts.send) {
          window.__BADI_SCRIPT_SHOTS__ = window.__BADI_SCRIPT_SHOTS__ || {};
          var id = "ss" + Date.now().toString(36) + Math.floor(Math.random() * 10000).toString(36);
          window.__BADI_SCRIPT_SHOTS__[id] = url;
          try { console.log("BADI::scriptshot " + JSON.stringify({ id: id, caption: String(opts.caption || "Chart screenshot"), chats: String(opts.chats || "") })); } catch (e) {}
        }
        return url;
      } catch (e) { return ""; }
    };
    /* ═══ Candle + chart colors from a script (user request) ═══
       Indicators.colors({ bull:'#22E08A', bear:'#FF4D5E', bg:'#0b0e14', ... }) — the script
       controls the candle colors and the chart background: bull/bear candles, bullVol/bearVol
       volumes, bg background, grid, axisText, crosshair, drawing — any hex/rgba, applied live
       on every chart pane on TOP of the app theme colors (the base always stays the app theme —
       the chart wears the app colors unless a script explicitly recolors it). { reset:true }
       returns to the pure app theme colors. Script colors survive dark/light switches because
       they are re-layered over the fresh theme on every switch. */
    window.Indicators.colors = function (ov) {
      try {
        if (!ov || typeof ov !== "object") return false;
        var KEYS = ["bg", "bull", "bear", "bullVol", "bearVol", "grid", "axisText", "crosshair", "drawing"];
        var user = {};
        if (!ov.reset) {
          KEYS.forEach(function (k) { if (typeof ov[k] === "string" && ov[k].trim()) user[k] = ov[k].trim(); });
          if (!Object.keys(user).length) return false;
          user = Object.assign({}, window.__BADI_CHART_USER__ || {}, user);
        }
        window.__BADI_CHART_USER__ = user;
        /* always rebuilt from the pure app theme — script colors never contaminate the base
           theme and { reset:true } restores it exactly */
        var base = (window.__badiThemeKit && window.__badiThemeKit.chartTheme(window.__BADI_APP_THEME__)) || window.__BADI_CHART_THEME__ || {};
        var merged = Object.assign({}, base, user);
        panes.forEach(function (p) { try { if (p.chart && typeof p.chart.setTheme === "function") p.chart.setTheme(merged); } catch (e) {} });
        try { if (window.__badiRefitIndicatorLabels) window.__badiRefitIndicatorLabels(); } catch (e) {}
        return true;
      } catch (e) { return false; }
    };
    /* ═══ Private virtual chart — Indicators.render(opts) (owner request) ═══
       The script builds its OWN chart off-screen and captures it — and the user's chart is
       never touched: no size change, no zoom change, no color change, nothing appears on
       screen. The private chart lives on a canvas the script owns that is NEVER attached to
       the page (the user cannot see it, not even for one frame) and it is destroyed the
       moment the capture is done. What the script controls:
         candles: 20         → the LAST 20 candles of the live pane (default: all of them)
         data: [...]         → the script's own candles [{time,open,high,low,close,volume}]
         width / height      → the picture size in px (default 1280x720, max 2000)
         scale: 2            → sharper bitmap 1..3 (default 2)
         symbol / tf         → the legend label + timeframe ('5m','1H',... default: the pane's)
         candleW: 14         → candle width in px (1..120); fit:true fits ALL candles instead
         bull / bear / bg    → quick colors: bullish, bearish, background
         colors: { bull, bear, bullVol, bearVol, bg, grid, axisText, crosshair }
                             → full color control of the private chart (any hex/rgba)
         show: ['RSI']       → copy ONLY the named indicators onto the private chart
         hide: ['EMA Cross'] → copy all indicators EXCEPT the named ones
         volume: false       → hide the volume bars (default: drawn)
         decimals: 2         → price-axis decimals for custom data
         format / quality    → 'png' (default) or 'jpeg' + jpeg quality 0.5..1
         send / caption / chats → the same ONE-message Telegram delivery as shot()
       returns the dataURL ('' on failure). */
    window.Indicators.render = function (opts) {
      try {
        opts = opts || {};
        /* source data: the script's own candles, or the real candles of a chart pane */
        var pn = (typeof opts.pane === "number") ? panes[Math.max(0, Math.min(panes.length - 1, opts.pane))] : (aPane() || panes[0]);
        var srcCh = (pn && pn.chart) || null;
        var data = (Array.isArray(opts.data) && opts.data.length) ? opts.data :
                   ((srcCh && srcCh.sim && srcCh.sim.candles) || null);
        if (!data || !data.length) return "";
        var cnt = Math.max(1, Math.min(3000, Number(opts.candles) || data.length));
        var noVol = opts.volume === false;
        var slice = data.slice(Math.max(0, data.length - cnt)).map(function (c) {
          var o = { time: c.time, open: c.open, high: c.high, low: c.low, close: c.close };
          if (!noVol && c.volume != null) o.volume = c.volume;
          return o;
        });
        /* the private canvas: script-owned, never in the page, invisible by design */
        var w = Math.max(160, Math.min(2000, Math.round(Number(opts.width) || 1280)));
        var h = Math.max(120, Math.min(2000, Math.round(Number(opts.height) || 720)));
        var scale = Math.max(1, Math.min(3, Number(opts.scale) || 2));
        var kk = (w * h * scale * scale > 4000000) ? Math.sqrt(4000000 / (w * h * scale * scale)) : 1;
        scale = Math.max(1, Math.floor(scale * kk * 100) / 100);
        var cv = document.createElement("canvas");
        cv.width = w; cv.height = h;      /* logical size first — the chart reads it as W/H */
        /* per-instance theme: the user's chart theme as base, the script overrides what it wants */
        var th = Object.assign({}, window.__BADI_CHART_THEME__ || { drawing: "#38bdf8", drawingActive: "#7dd3fc" });
        var COLS = { bg: 1, bull: 1, bear: 1, bullVol: 1, bearVol: 1, grid: 1, axisText: 1, crosshair: 1 };
        var one = (opts.colors && typeof opts.colors === "object") ? opts.colors : {};
        Object.keys(COLS).forEach(function (k2) {
          if (typeof one[k2] === "string" && one[k2].trim()) th[k2] = one[k2].trim();
          else if (typeof opts[k2] === "string" && opts[k2].trim()) th[k2] = opts[k2].trim();
        });
        var tfL = String(opts.tf || (pn && pn.tf) || "1m");
        var vc = new window.BadiCharts(cv, {
          symbol: { label: String(opts.symbol || (pn && pn.asset) || "SYMBOL"), priceScale: 100,
                    decimals: Number(opts.decimals) || ((srcCh && srcCh.symbol && srcCh.symbol.decimals) || 2) },
          timeframe: (typeof tfMs === "function") ? { label: tfL, ms: tfMs(tfL) } : { label: tfL, ms: 60000 },
          theme: th,
          /* v3.0.36 (owner command): screenshots show candle times in the user's LOCAL timezone
             too — same zone as the live panes (window.__BADI_LOCAL_TZ set by the studio page;
             inline fallback keeps this block self-contained). Data stays Unix seconds. */
          timezone: (window.__BADI_LOCAL_TZ != null) ? window.__BADI_LOCAL_TZ
                    : (function () { try { return Intl.DateTimeFormat().resolvedOptions().timeZone || null; } catch (e) { return null; } })(),
          hour12: false
        });
        /* the canvas is detached so the library's own resize() skips it — size + layout by hand */
        if (scale > 1) {
          cv.width = Math.round(w * scale); cv.height = Math.round(h * scale);
          vc.ctx.setTransform(scale, 0, 0, scale, 0, 0);
          try { vc.dpr = scale; } catch (e) {}
        }
        try { vc.updateLayout(); vc.invalidateTimeMarks(); vc.autoScale(); vc.invalidate(); } catch (e) {}
        /* copy the pane's indicators onto the private chart (copies — the real chart is untouched) */
        var want = function (list) { return (list || []).map(function (s) { return String(s || "").toLowerCase().replace(/\.(badi|js)$/i, "").trim(); }).filter(function (s) { return s; }); };
        var hideW = want(opts.hide), onlyW = (opts.show && opts.show.length) ? want(opts.show) : null;
        if (srcCh && srcCh.indicatorStates && srcCh._customIndicators) {
          srcCh.indicatorStates.forEach(function (st, id) {
            var def = srcCh._customIndicators.get(id);
            if (!def) return;
            var pool = [String((def && def.label) || "")];
            try { var fl = files.find(function (xx) { return xx.id === id; }); if (fl && fl.fileName) pool.push(String(fl.fileName)); } catch (e) {}
            try { if (HID_IND[id] && HID_IND[id].fileName) pool.push(String(HID_IND[id].fileName)); } catch (e) {}
            pool = pool.map(function (s) { return String(s).toLowerCase().replace(/\.(badi|js)$/i, "").trim(); });
            var inL = function (list) { for (var i = 0; i < list.length; i++) if (pool.indexOf(list[i]) >= 0) return true; return false; };
            try {
              if (onlyW) { if (inL(onlyW)) vc.addIndicator(def, {}); }
              else if (!inL(hideW)) vc.addIndicator(def, {});
            } catch (e) {}
          });
        }
        /* data + viewport: fit everything, or a fixed candle width, then ONE manual render */
        vc.setData(slice);
        if (opts.fit) { try { vc.fit(); } catch (e) {} }
        else if (Number(opts.candleW) > 0) { try { vc.barSpacing = Math.max(1, Math.min(120, Number(opts.candleW))); vc.invalidate(); } catch (e) {} }
        vc.render(performance.now());
        var fmt = (String(opts.format || "png").toLowerCase() === "jpeg") ? "image/jpeg" : "image/png";
        var url = "";
        try { url = cv.toDataURL(fmt, Math.max(0.5, Math.min(1, Number(opts.quality) || 0.95))); } catch (e) {}
        vc.destroy();                 /* listeners + caches go — nothing of the private chart survives */
        if (!url) return "";
        if (opts.send) {
          window.__BADI_SCRIPT_SHOTS__ = window.__BADI_SCRIPT_SHOTS__ || {};
          var id = "vr" + Date.now().toString(36) + Math.floor(Math.random() * 10000).toString(36);
          window.__BADI_SCRIPT_SHOTS__[id] = url;
          try { console.log("BADI::scriptshot " + JSON.stringify({ id: id, caption: String(opts.caption || "Chart screenshot"), chats: String(opts.chats || "") })); } catch (e) {}
        }
        return url;
      } catch (e) { return ""; }
    };
    /* ═══ Free image composition in the page — Indicators.compose(opts) (owner request) ═══
       The script draws ANY picture it wants on its own private off-screen canvas and can send it
       to Telegram — the chart library is not involved at all and nothing on the screen is touched
       or captured: the pixels are created by the script's own drawing commands.
         width / height     → the picture size in px (default 800x500, max 2000x2000)
         bg                 → an initial background fill color (optional)
         draw               → YOUR function: function (ctx, w, h) { ...any Canvas 2D drawing... }
                              text, rectangles, circles, lines, gradients, anything — the full
                              Canvas 2D API is yours
         format / quality   → 'png' (default) or 'jpeg' + jpeg quality 0.5..1
         send / caption / chats → ONE Telegram message: the caption rides ON the photo
       returns the dataURL ('' on failure). */
    window.Indicators.compose = function (opts) {
      try {
        opts = opts || {};
        var w = Math.max(160, Math.min(2000, Math.round(Number(opts.width) || 800)));
        var h = Math.max(120, Math.min(2000, Math.round(Number(opts.height) || 500)));
        var cv = document.createElement("canvas");
        cv.width = w; cv.height = h;      /* private canvas — never attached to the page */
        var ctx = cv.getContext("2d");
        if (!ctx) return "";
        if (typeof opts.bg === "string" && opts.bg.trim()) { ctx.fillStyle = opts.bg.trim(); ctx.fillRect(0, 0, w, h); }
        if (typeof opts.draw === "function") opts.draw(ctx, w, h);
        var fmt = (String(opts.format || "png").toLowerCase() === "jpeg") ? "image/jpeg" : "image/png";
        var url = "";
        try { url = cv.toDataURL(fmt, Math.max(0.5, Math.min(1, Number(opts.quality) || 0.95))); } catch (e) {}
        cv = null;
        if (!url) return "";
        if (opts.send) {
          window.__BADI_SCRIPT_SHOTS__ = window.__BADI_SCRIPT_SHOTS__ || {};
          var id = "cp" + Date.now().toString(36) + Math.floor(Math.random() * 10000).toString(36);
          window.__BADI_SCRIPT_SHOTS__[id] = url;
          try { console.log("BADI::scriptshot " + JSON.stringify({ id: id, caption: String(opts.caption || "Chart screenshot"), chats: String(opts.chats || "") })); } catch (e) {}
        }
        return url;
      } catch (e) { return ""; }
    };
    /* ═══ Image composition in the PYTHON engine — Indicators.composePy(opts) (owner request) ═══
       The same freedom through the OTHER path: the script hands a small JSON command list to the
       desktop and PYTHON composes the picture with Qt/QPainter (the desktop's own drawing library
       — the chart library is untouched) and posts it to Telegram itself. App-grade text rendering:
       sharp Arabic/Unicode text at any size. Closed, safe command set — files, network and the
       screen are unreachable:
         {op:'fill',   color, x, y, w, h, r?, border?, borderW?}   ← rectangle (r = corner radius)
         {op:'line',   color, width?, x1, y1, x2, y2}
         {op:'circle', color, x, y, w, h, border?}                 ← ellipse (border = outline width)
         {op:'text',   text, x, y, size?, color?, bold?, align?('left|center|right'), w?, h?}
         {op:'poly',   color, points:[[x,y],...], border?, close?}  ← polygon (close:false = polyline)
       opts: { width, height, bg, commands: [...], caption, chats }
       returns true when the request was queued — the desktop draws and sends (fire-and-forget). */
    window.Indicators.composePy = function (opts) {
      try {
        opts = opts || {};
        var cmds = Array.isArray(opts.commands) ? opts.commands : [];
        if (!cmds.length) return false;
        var spec = { width: Number(opts.width) || 800, height: Number(opts.height) || 500,
                     bg: String(opts.bg || ""), caption: String(opts.caption || "Chart screenshot"),
                     chats: String(opts.chats || ""), commands: cmds };
        var js = JSON.stringify(spec);
        if (js.length > 12000) return false;      /* keep the console-bridge payload small */
        try { console.log("BADI::composepy " + js); } catch (e) { return false; }
        return true;
      } catch (e) { return false; }
    };
  } catch (e) {}
}

/* Market open/closed: the local board carries no server state at all (the candles
   server is fully removed — owner order 2026-11-18), so the LOCAL clock rules decide:
   OTC and crypto always open, forex closed on the UTC weekend window */
function badiMarketOpen(name) {
  var n = String(name || "");
  var bd = (typeof BOARD !== "undefined" && BOARD) ? BOARD : [];
  for (var bi = 0; bi < bd.length; bi++) {
    if (bd[bi] && bd[bi].name === n && typeof bd[bi].open === "boolean") return bd[bi].open;
  }
  if (n.indexOf("OTC") >= 0) return true;            /* OTC pairs are always open */
  if (/BTC|ETH/.test(n)) return true;                /* crypto currencies are always open */
  var d = new Date(), day = d.getUTCDay(), h = d.getUTCHours() + d.getUTCMinutes() / 60;
  return !((day === 6) || (day === 5 && h >= 22) || (day === 0 && h < 22));
}
function badiMarketInfo(name) {
  var n = String(name || (aPane() && aPane().asset) || CUR_ASSET || "");
  var bd = (typeof BOARD !== "undefined" && BOARD) ? BOARD : [];
  var it = bd.filter(function (x) { return x.name === n; })[0] || null;
  return { name: n, payout: it ? Number(it.payout || 0) : 85,
           open: badiMarketOpen(n), otc: n.indexOf("OTC") >= 0 };
}

/* Called synchronously before DOMContentLoaded so it covers the boot files too */
patchIndicatorEnv();
augmentIndicators();

/* ---- Python indicator layer inside the chart ----
   the name shown on the chart = the file name the user chose (without the extension) */
/* ═══ v3.0.58 + v3.0.64 (أمر المالك: «المؤشرات التي تم اطفائها من ايقونة البطاقة
   التي على الشارت يجب ان تنطفئ على جميع النضام — لماذا اشارتها مزالت تصل») —
   FULL-SYSTEM indicator off, for EVERY kind this time:
   1) The chart-card icon's hide/show click reports to the desktop through the
      BADI::indvis command for ALL indicators — Python files, plain JS files
      and encrypted .badi alike. v3.0.58 reported Python-engine ids only
      (if (!PY[id]) return) — a hidden JS indicator kept firing its signals:
      the page loop below and Python's fireSignal both ran untouched. Now the
      id enters Python's system-wide pause set (_py_paused) and fireSignal
      drops its signals on the floor — no card, no Telegram — until the icon
      shows it again.
   2) The page keeps its own visibility map (__badiIndVis) and the signal loop
      (runSignals/scanSignals) skips a hidden indicator's calculate/signal:
      the SIG_DEFS def is a SEPARATE compile from the chart's def, so the
      chart's own visibility guard never covered it.
   3) Every hidden indicator on the page skips its calculate() — no invisible
      CPU burn per tick while it is off; showing it recomputes fresh (the
      library's hide action re-runs computeIndicators itself).
   Programmatic setIndicatorVisible (screenshots) never notifies — a capture
   hides/restores indicators synchronously and is not a user off. ═══ */
(function () {
  window.__badiIndVis = window.__badiIndVis || {};
  var P = window.BadiCharts && window.BadiCharts.prototype;
  if (!P || P.__badiIndFullOff) return;
  function indLabel(st, id) {
    try {
      var l = (st && st.def && st.def.label) || (PY[id] && PY[id].label) || "";
      return String(l || id);
    } catch (e) { return String(id); }
  }
  function notifyIndVis(ch, id) {
    try {
      var st = ch && ch.indicatorStates && ch.indicatorStates.get ? ch.indicatorStates.get(id) : null;
      if (!st) return;
      var vis = st.visible !== false;
      window.__badiIndVis[String(id)] = vis;    /* the page's own truth for the signal loop */
      if (!window.__BADI_EMBEDDED) return;      /* no desktop bridge in the plain browser page */
      console.log("BADI::indvis " + JSON.stringify({ id: String(id), visible: vis, label: indLabel(st, id) }));
    } catch (e) {}
  }
  window.__badiNotifyIndVis = notifyIndVis;     /* fresh (re)adds report the live state — clears a stale pause */
  if (typeof P._handleIconClick === "function") {
    var origIcon = P._handleIconClick;
    P._handleIconClick = function (indId, iconId, anchor) {
      var r = origIcon.apply(this, arguments);
      if (iconId === "hide") notifyIndVis(this, indId);   /* programmatic setIndicatorVisible (screenshots) never notifies */
      return r;
    };
  }
  if (typeof P.addIndicator === "function") {
    var origAdd = P.addIndicator;
    P.addIndicator = function (idOrDef, config) {
      var r = origAdd.apply(this, arguments);
      try {
        var id = (idOrDef && typeof idOrDef === "object" && idOrDef.id) ? idOrDef.id : idOrDef;
        var st = this.indicatorStates && this.indicatorStates.get ? this.indicatorStates.get(id) : null;
        if (st && st.def && typeof st.def.calculate === "function" && !st.def.__badiVisGuard) {
          var realCalc = st.def.calculate;
          st.def.calculate = function (candles, settings) {
            if (st.visible === false) return null;      /* OFF = nothing computed */
            return realCalc.call(this, candles, settings);
          };
          st.def.__badiVisGuard = true;
        }
      } catch (e) {}
      return r;
    };
  }
  P.__badiIndFullOff = true;
})();

function pyRegister(id, meta, fileName) {
  var label = String(fileName || (meta && meta.label) || id).replace(/\.(js|py)$/i, "");
  if (PY[id]) {
    PY[id].label = label;
    PY[id].type = (meta.type === "pane" ? "pane" : "overlay");
    /* v3.0.89: حالة الشارت تتبع النوع الحقيقي دائمًا (القائمة المستعادة عند الإقلاع
       تسجّل قبل تشغيل المحرك)، وإن فقد الشارت الحالة كلها (حذف من أيقونة السلة)
       يُعاد التسجيل من جديد — لا بقاء بلا خط على الشارت */
    var __pch = window.__badiPCH ? window.__badiPCH() : null;
    var __st = null;
    try { __st = __pch && __pch.indicatorStates && __pch.indicatorStates.get ? __pch.indicatorStates.get(id) : null; } catch (e) {}
    if (!__st) {
      delete PY[id];
    } else {
      try {
        if (__st.def && __st.def.type !== PY[id].type) {
          __st.def.type = PY[id].type;
          __pch.updateLayout(); __pch.computeIndicators(); __pch.autoScale(); __pch.invalidate();
        }
      } catch (e) {}
      /* v3.0.64: keep Python's system pause set in sync with the chart truth on every
         (re)compile — a re-run after stop clears the stale pause, a recompile while
         the indicator is hidden keeps it paused (no signals while off) */
      if (window.__badiNotifyIndVis) {
        try { window.__badiNotifyIndVis(__pch, id); } catch (e) {}
      }
      return;
    }
  }
  PY[id] = { label: label, type: meta.type === "pane" ? "pane" : "overlay",
             values: null, range: null };
  var PAL = ["#38bdf8", "#a78bfa", "#34d399", "#f87171", "#facc15", "#f472b6", "#60a5fa"];
  var state = PY[id];
  var def = {
    label: state.label,
    type: state.type,
    color: "#38bdf8",
    settings: meta.settings || {},
    calculate: function () { return state.values; },
    getRange: function () {
      return (state.range && state.range.length === 2) ? { min: state.range[0], max: state.range[1] } : undefined;
    },
    render: function (ctx, v, h, s) {
      if (!v) return;
      var ci = 0;
      for (var key in v) {
        if (!Object.prototype.hasOwnProperty.call(v, key)) continue;
        var arr = v[key];
        if (!Array.isArray(arr)) continue;
        ctx.strokeStyle = ci === 0 ? ((s && s.color) || this.color) : PAL[ci % PAL.length];
        ci++;
        ctx.lineWidth = 1.6;
        ctx.beginPath();
        var st = false;
        for (var i = h.firstIdx; i <= h.lastIdx; i++) {
          var val = arr[i];
          if (val == null || !isFinite(val)) { st = false; continue; }
          var x = h.indexToX(i);
          var y = this.type === "pane" ? h.paneToY(val) : h.priceToY(val);
          if (!st) { ctx.moveTo(x, y); st = true; } else ctx.lineTo(x, y);
        }
        ctx.stroke();
      }
    }
  };
  var g = guardDef({ id: id, fileName: state.label }, def);
  var pch = window.__badiPCH ? window.__badiPCH() : null;
  if (pch) pch.addIndicator(g, { onEdit: function () { openFile(id); } });
  /* v3.0.64: fresh add — the indicator is visible and fully alive system-wide;
     report it so Python drops any pause left from an earlier hide of this id */
  if (window.__badiNotifyIndVis) {
    try { window.__badiNotifyIndVis(pch, id); } catch (e) {}
  }
  forceRecalc();
}

/* ---- App theme → page: CSS variables + chart colors + Monaco theme ---- */
function defineMonAppThemes() {
  try {
    if (!window.monaco || !window.__badiThemeKit) return;
    var t = window.__BADI_APP_THEME__;
    if (!t || !t.c) return;
    monaco.editor.defineTheme("badi-app-dark", window.__badiThemeKit.monTheme({ dark: true, c: t.c }));
    monaco.editor.defineTheme("badi-app-light", window.__badiThemeKit.monTheme({ dark: false, c: t.c }));
  } catch (e) {}
}
window.__badiDefineMonThemes = defineMonAppThemes;
function applyAppTheme(t) {
  if (!t || !t.c || !window.__badiThemeKit) return;
  window.__BADI_APP_THEME__ = t;
  /* The app language travels with the theme — the bottom info bar uses it for connected/live */
  if (t.lang) { window.__BADI_LANG__ = t.lang; try { document.documentElement.lang = t.lang; } catch (e) {} }
  /* The app language changed — refresh the Signals/History tab labels and the empty-state texts */
  try { if (typeof renderSignals === "function") renderSignals(); } catch (e) {}
  /* v3.0.39: تسميات «أدواتي» تتبع لغة التطبيق (زر الشريط + زر المحرر + البطاقة إن كانت مفتوحة) */
  try { if (typeof refreshMyToolsStatic === "function") refreshMyToolsStatic(); } catch (e) {}
  /* v3.0.51: عنوان زر «نوع الشموع» يتبع لغة التطبيق (والبطاقة إن كانت مفتوحة) */
  try { if (typeof refreshCtStatic === "function") refreshCtStatic(); } catch (e) {}
  try { window.__badiThemeKit.applyVars(t); } catch (e) {}
  var ct = window.__badiThemeKit.chartTheme(t);
  if (ct) ct = Object.assign({}, ct, window.__BADI_CHART_USER__ || {});   /* script colors (Indicators.colors) layered over the app colors */
  if (ct) window.__BADI_CHART_THEME__ = ct;
  /* Chart color = app color: applied immediately to every open panel (and a new panel inherits it when created)
     v3.0.88 (شكوى المالك: «زر تغيير لون التطبيق يتجمد لثواني»): إعادة تلوين كل لوحة
     تعني إعادة رسم كاملة لكل شارت — كانت كل اللوحات تُرسم في إطار واحد فتجمّد النافذة.
     الآن الألوان تُطبَّق فورًا (متغيرات CSS في اللحظة نفسها) وكل لوحة تتبع في إطار
     مستقل عبر requestAnimationFrame — التحول يكتمل في رمشة والعين ولا إطار يحمل كل العمل. */
  try {
    if (typeof panes !== "undefined" && panes && panes.forEach) {
      const _pt = panes.slice();
      (function _nextPane() {
        if (!_pt.length) return;
        const p = _pt.shift();
        try { if (p.chart && typeof p.chart.setTheme === "function") p.chart.setTheme(ct); } catch (e) {}
        requestAnimationFrame(_nextPane);
      })();
    }
  } catch (e) {}
  /* Indicator label colors follow the theme too (owner report) — re-fit after the new
     chart colors land so black-on-dark / white-on-light names can never come back */
  try { if (window.__badiRefitIndicatorLabels) window.__badiRefitIndicatorLabels(); } catch (e) {}
  window.__BADI_MONACO_THEME__ = t.dark ? "badi-app-dark" : "badi-app-light";
  try {
    defineMonAppThemes();
    if (window.monaco && monacoReady && typeof ed !== "undefined" && ed)
      ed.updateOptions({ theme: window.__BADI_MONACO_THEME__ });
  } catch (e) {}
  try { send("theme", t.dark ? "1" : "0"); } catch (e) {}
}

function defineBadiApp() {
  /* ─── GL-aware capture composite (BADI-CHARTS v2.38.2 WebGL edition) ───
     With WebGL active the background/grid/candles/volume are drawn on the library's internal GL canvas
     BEHIND the Canvas-2D canvas — a capture of the 2D canvas alone would miss the candles.
     This helper returns an offscreen canvas = GL layer underneath + 2D canvas on top (the
     exact on-screen result). With WebGL inactive it returns the original canvas untouched. */
  window.__badiGLComposite = function (cv) {
    try {
      if (!cv || !cv.parentElement || !cv.parentElement.querySelectorAll) return cv;
      var sibs = cv.parentElement.querySelectorAll("canvas");
      var glc = null;
      for (var i = 0; i < sibs.length; i++) { if (sibs[i] !== cv) { glc = sibs[i]; break; } }
      if (!glc || !glc.width || !glc.height) return cv;
      var off = document.createElement("canvas");
      off.width = cv.width; off.height = cv.height;
      var cx = off.getContext("2d");
      if (!cx) return cv;
      cx.drawImage(glc, 0, 0, off.width, off.height);
      cx.drawImage(cv, 0, 0);
      return off;
    } catch (e) { return cv; }
  };

  window.__badiApp = {
    /* v3.0.47 (أمر المالك: «في زر تنزيل الشموع ضع دائرة تحميل تضهر للمستخدم
       انه تم تنزيل الشموع») — نهاية التنزيل: المحرك يبلغ الزر بعد كتابة الملف
       (webCall "__badiApp.dlDone(...)" بعد saveCandlesFile) فتتحول دائرة
       التحميل على زر التنزيل لعلامة صح خضراء أو × حمراء عند الفشل. dlDone هنا
       داخل الجسر نفسه لأن هذا الكائن يُعرَّف بعد سكربت الصفحة ويعيد تعريف
       __badiApp كاملًا. */
    dlDone: function (ok) {
      try { if (typeof window.__badiDlDone === "function") window.__badiDlDone(!!ok); } catch (e) {}
    },
    setMarket: function (m) {
      try { console.log("BADI::dbg setMarket " + JSON.stringify(m && m.label));
            if (window.__badiSetMarket) window.__badiSetMarket(m); } catch (e) {}
    },
    setAssets: function (list) {
      /* The added-currencies list is managed by the app settings panel — pushed here and the chips update */
      try {
        var arr = (typeof list === "string") ? JSON.parse(list) : (list || []);
        if (!Array.isArray(arr)) return;
        /* v3.0.6: نحافظ على ترتيب بايثون (الافتراضية USDDZD أولًا) بدل إعادة الترتيب حسب اللوحة */
        window.ADDED = arr.filter(function (n) { return boardNames().indexOf(n) >= 0; });
        try { localStorage.setItem(ASSETS_KEY, JSON.stringify(window.ADDED)); } catch (e) {}
        renderAssets();
      } catch (e) {}
    },
    setBoard: function (list) {
      /* The REAL candles-server board (Quotex instruments) — replaces the local simulation board:
         same items the page already understands (name/payout/flag) + open + flag2 + the raw code */
      try {
        var arr = (typeof list === "string") ? JSON.parse(list) : (list || []);
        if (!Array.isArray(arr) || !arr.length) return;
        BOARD = arr.map(function (x) {
          return { name: String(x.name || ""), payout: Number(x.payout || 0),
                   open: (x.open === undefined) ? true : !!x.open,
                   flag: String(x.flag || ""), flag2: String(x.flag2 || ""),
                   key: String(x.code || "") };
        });
        window.ADDED = boardNames().filter(function (n) { return (window.ADDED || []).indexOf(n) >= 0; });
        renderAssets();
        if (typeof renderAssetMenu === "function") renderAssetMenu();
        var pr = window.__badiPrimary ? window.__badiPrimary() : null;
        if (pr) { var i2 = paneIdxByAsset(pr.asset); if (i2 >= 0) renderPaneHead(i2); }
      } catch (e) {}
    },
    setSound: function (on) {
      /* Signal sounds state is also managed from the desktop settings panel (user request) */
      try {
        soundOn = !!on;
        try { localStorage.setItem("badiSound", soundOn ? "1" : "0"); } catch (e) {}
        renderSigSound();
      } catch (e) {}
    },
    getSound: function () { return !!soundOn; },
    setStatusBar: function (on) {
      /* Show/hide the bottom status bar from the settings panel (user request) */
      try {
        window.__BADI_UI__.sb = !!on;
        try { localStorage.setItem("badiStatusBar", window.__BADI_UI__.sb ? "1" : "0"); } catch (e) {}
        var b = document.getElementById("statusBar");
        if (b) b.style.display = window.__BADI_UI__.sb ? "" : "none";
      } catch (e) {}
    },
    getStatusBar: function () { return !!(window.__BADI_UI__ && window.__BADI_UI__.sb); },
    setCd: function (on) {
      /* Show/hide the countdown beside the live candle from the settings panel (user request) */
      try {
        window.__BADI_UI__.cd = !!on;
        try { localStorage.setItem("badiCd", window.__BADI_UI__.cd ? "1" : "0"); } catch (e) {}
        (typeof panes !== "undefined" && panes.forEach ? panes : []).forEach(function (p) {
          if (p && p.chart && typeof p.chart.setCountdown === "function") {
            try { p.chart.setCountdown({ enabled: window.__BADI_UI__.cd }); } catch (e) {}
          }
        });
      } catch (e) {}
    },
    getCd: function () { return !!(window.__BADI_UI__ && window.__BADI_UI__.cd); },
    /* ─── Chart colors from the desktop settings panel (user request) ───
       The desktop edits candles / background / grid / borders here; the page keeps
       storing them in badiChartColors and repaints every pane live. */
    getChartColors: function () {
      try { loadChartColors(); return JSON.stringify(chartColors || {}); } catch (e) { return "{}"; }
    },
    setChartColor: function (key, val) {
      try {
        var k = String(key || ""), v = String(val || "");
        /* v3.0.66 (owner: «بطاقة… لون الشموع باثر») — the candle wick/border
           keys (single + per-direction) join the desktop settings card. */
        var allowed = ["bull", "bear", "bullVol", "bearVol", "bg", "grid", "axisText", "crosshair", "drawing", "axisBorder",
                       "wick", "candleBorder", "wickUp", "wickDown", "borderUp", "borderDown"];
        if (allowed.indexOf(k) < 0) return false;
        if (!/^#[0-9a-fA-F]{6}$/.test(v)) return false;
        loadChartColors();
        chartColors[k] = v;
        saveChartColors();
        applyChartColors();
        return true;
      } catch (e) { return false; }
    },
    /* v3.0.66 (owner: «إعادة الشموع») — resets ONLY the candle fields (body /
       wick / border — single and per-direction); background, grid and every
       other chart color stay exactly as they are. */
    resetCandleColors: function () {
      try {
        loadChartColors();
        ["bull", "bear", "wick", "candleBorder", "wickUp", "wickDown", "borderUp", "borderDown"]
          .forEach(function (k) { delete chartColors[k]; });
        saveChartColors();
        applyChartColors();
        return JSON.stringify(chartColors || {});
      } catch (e) { return "{}"; }
    },
    resetChartColor: function (key) {
      try {
        loadChartColors();
        resetOneChartColor(String(key || ""));
        return JSON.stringify(chartColors || {});
      } catch (e) { return "{}"; }
    },
    resetChartColors: function () {
      try {
        resetAllChartColors();
        return JSON.stringify(chartColors || {});
      } catch (e) { return "{}"; }
    },
    setCandles: function (arr) {
      try {
        console.log("BADI::dbg setCandles n=" + ((arr || []).length));
        var pr = window.__badiPrimary ? window.__badiPrimary() : null;
        if (!pr) return;
        /* v3.0.45 — عقد المالك: «عندما يتم ارسال الشموع الى الشارت لا يتم لمسهم
           مرة اخرى اطلاقا … سد الثغرات يحدّث الشمعة الحالية دون تحديث الشارت».
           نفس العملة/الفريم بعد أول رسم = إلحاق الجديد + تحديث الشمعة الحالية
           عبر __badiApplyTail — بلا setData إطلاقًا. setData يعود فقط:
           أول رسم / تغيير العملة أو الفريم (العرض الافتراضي) / نافذة أعمق حقيقية
           (رأس أقدم = جلب جديد بعد تغيير العمق أو المحو) بـ keepView. */
        var a = normArr(arr || []);
        var key = badiWinKey(pr);
        var lw = pr.__badiWin;
        var sameKey = !!(lw && lw.key === key && lw.n > 0);
        if (sameKey && pr.dataArr && pr.dataArr.length &&
            pr.chart && typeof pr.chart.update === "function") {
          if (a.length && a[0].time < lw.head && a[a.length - 1].time >= lw.tail) {
            /* نافذة أعمق حقيقية (رأس أقدم وطرف أحدث أو مساوٍ): بيانات جديدة
               بعد تغيير العمق/المحو — تُرسم كاملة بـ keepView (لا سرقة مكان
               المستخدم — نفس سلوك v3.0.44 للنافذة الأحدث/الأطول) */
            var d2 = badiStableWin(pr, a, true);
            if (d2.apply) {
              pr.dataArr = a;
              pr.chart.setData(pr.dataArr, { keepView: true });
              if (window.__badiUpdateEmpty) window.__badiUpdateEmpty(pr);
              runSignals();
            }
            return;
          }
          __badiApplyTail(pr, a);          /* سد الثغرات = إلحاق + تحديث الحالية */
          return;
        }
        /* v3.0.44: مضاد الرمش — النافذة لا ترجع للخلف، وإعادة الدفع لنفس العملة
           بـ keepView (لا سرقة مكان المستخدم)؛ أول رسم وتغيير العملة بالعرض الافتراضي */
        var d = badiStableWin(pr, a, false);
        if (!d.apply) return;
        pr.dataArr = a;
        pr.chart.setData(pr.dataArr, { keepView: !!d.keepView });
        if (window.__badiUpdateEmpty) window.__badiUpdateEmpty(pr);   /* الرسم الفارغ الصادق */
        runSignals();
      } catch (e) { console.log("BADI::dbg setCandles ERR " + e); }
    },
    setCandlesLive: function (arr) {
      /* لفّ الشمعة (شمعة جديدة بدأت).
         v3.0.45 — عقد المالك: «عندما يتم ارسال الشموع الى الشارت لا يتم لمسهم
         مرة اخرى اطلاقا … يجب ان تحدث الشمعة الحالية دون تحديث الشارت»: نفس
         العملة/الفريم = إلحاق الشمعة الجديدة + تحديث الحالية عبر chart.update
         فقط — بلا setData ولا إعادة رسم للنافذة إطلاقًا (كانت تعيد الاستبدال
         الكامل كل لفّ حتى مع keepView). لقطة أقدم تُهمَل، والعملة/الفريم الجديد
         يمر عبر setCandles بالعرض الافتراضي كما هو. */
      try {
        var pr = window.__badiPrimary ? window.__badiPrimary() : null;
        if (!pr) return;
        var a = normArr(arr || []);
        if (!a.length) return;
        var key = badiWinKey(pr);
        var lw = pr.__badiWin;
        if (lw && lw.key === key && lw.n > 0 && pr.dataArr && pr.dataArr.length &&
            pr.chart && typeof pr.chart.update === "function") {
          __badiApplyTail(pr, a);
          return;
        }
        /* أول رسم لهذه اللوحة/مفتاح جديد — v3.0.44: مضاد الرمش (لقطة أقدم/أقصر
           بنفس الطرفين تُهمَل) بـ keepView */
        var d = badiStableWin(pr, a, true);
        if (!d.apply) return;
        pr.dataArr = a;
        pr.chart.setData(pr.dataArr, {keepView: true});
        if (window.__badiUpdateEmpty) window.__badiUpdateEmpty(pr);
        runSignals();
      } catch (e) { console.log("BADI::dbg setCandlesLive ERR " + e); }
    },
    setLoading: function (on) {
      /* طبقة تحميل واحدة فوق الشارت (أمر المالك v3.0.8: «ابقي فقط طبقة تحميل
         ضعها سوداء وليس زرقاء وتحت دائرة تحميل ضف عداد تبع ثواني»): خلفية سوداء
         صلبة بلا زرقة + دائرة دوّان + عداد ثواني تحتها يصعد كل ثانية ما دامت
         الطبقة ظاهرة ويبدأ من صفر مع كل ظهور — تختفي مع أول دفعة شموع */
      try {
        var pr = window.__badiPrimary ? window.__badiPrimary() : null;
        if (!pr || !pr.el) return;
        var host = pr.el.querySelector(".pane-cv") || pr.el;
        var ov = document.getElementById("__badiLoadSpin");
        if (!ov) {
          if (getComputedStyle(host).position === "static") host.style.position = "relative";
          ov = document.createElement("div");
          ov.id = "__badiLoadSpin";
          ov.style.cssText = "position:absolute;inset:0;display:none;align-items:center;"
            + "justify-content:center;flex-direction:column;gap:14px;z-index:40;"
            + "background:#000;";
          /* أيقونة التطبيق (الشموع الثلاثة من أول الشعار) بدل دائرة التحميل —
             أمر المالك v3.0.51: حركة الشعار الأصلية نفسها حرفيًا بلا أي حركة
             إضافية (رسم الخطوط واحدًا واحدًا ثم ظهور الجسم ثم النبضة الواحدة
             للشموع الثلاث معًا) وتُعاد بخدعة شاشة البداية نفسها (إزالة play
             ثم reflow ثم إعادتها) فتظل تدور طوال مدة التحميل؛ عداد الثواني
             أسفلها لم يُمَس */
          var ic = document.createElement("div");
          ic.className = "__badiCnd play";
          ic.innerHTML = '<svg viewBox="-2 -4 68 64" width="66" height="62" aria-hidden="true"><g class="pulse" fill="none" stroke="currentColor" stroke-width="5" stroke-linecap="round"><path class="dr" style="--t:.45s;--d:.15s" pathLength="1" d="M10 14V46"/><path class="dr" style="--t:.25s;--d:.5s" pathLength="1" d="M10 21H2"/><path class="dr" style="--t:.25s;--d:.6s" pathLength="1" d="M10 39H18"/><rect class="body" x="24" y="12" width="16" height="32" rx="3" fill="currentColor" stroke="none"/><path class="dr" style="--t:.3s;--d:.8s" pathLength="1" d="M32 12V0"/><path class="dr" style="--t:.3s;--d:.8s" pathLength="1" d="M32 44V54"/><path class="dr" style="--t:.45s;--d:.55s" pathLength="1" d="M54 22V54"/><path class="dr" style="--t:.25s;--d:.9s" pathLength="1" d="M54 29H46"/><path class="dr" style="--t:.25s;--d:1s" pathLength="1" d="M54 47H62"/></g></svg>';
          var sec = document.createElement("div");
          sec.id = "__badiLoadSec";
          sec.style.cssText = "color:#c9d1d9;font-size:15px;letter-spacing:.5px;"
            + "font-variant-numeric:tabular-nums;";
          sec.textContent = "0s";
          ov.appendChild(ic); ov.appendChild(sec);
          var st = document.createElement("style");
          st.textContent = ".__badiCnd{color:var(--accent,#43d9ff)}"
            + ".__badiCnd svg{display:block;overflow:visible}"
            + ".__badiCnd .dr{stroke-dasharray:1;stroke-dashoffset:1;opacity:0}"
            + ".__badiCnd .body{opacity:0;transform-box:fill-box;transform-origin:center}"
            + ".__badiCnd .pulse{transform-box:fill-box;transform-origin:center}"
            + ".__badiCnd.play .dr{animation:__badiCndDraw var(--t) cubic-bezier(.65,0,.35,1) var(--d) both}"
            + ".__badiCnd.play .body{animation:__badiCndBody .7s cubic-bezier(.34,1.56,.64,1) .40s both}"
            + ".__badiCnd.play .pulse{animation:__badiCndPulse .6s ease-in-out 1.30s both}"
            + "@keyframes __badiCndDraw{0%{opacity:0;stroke-dashoffset:1}1%{opacity:1}"
            + "100%{opacity:1;stroke-dashoffset:0}}"
            + "@keyframes __badiCndBody{0%{opacity:0;transform:scaleY(0)}25%{opacity:1}"
            + "100%{opacity:1;transform:scaleY(1)}}"
            + "@keyframes __badiCndPulse{0%,100%{transform:scale(1)}50%{transform:scale(1.07)}}"
            + "@media(prefers-reduced-motion:reduce){.__badiCnd .dr{opacity:1!important;"
            + "animation:none!important;stroke-dashoffset:0!important}"
            + ".__badiCnd .body{opacity:1!important;animation:none!important;transform:none!important}"
            + ".__badiCnd .pulse{animation:none!important;transform:none!important}}";
          document.head.appendChild(st);
          host.appendChild(ov);
        }
        /* عداد الثواني: يصعد كل ثانية ما دامت الطبقة ظاهرة (استدعاءات syncFull
           المتكررة بـ on=true لا تصفّره — المؤقّت واحد) ويتوقف ويصفّر مع الإخفاء */
        if (on) {
          if (!window.__badiLoadTimer) {
            window.__badiLoadN = 0;
            var s0 = document.getElementById("__badiLoadSec");
            if (s0) s0.textContent = "0s";
            window.__badiLoadTimer = setInterval(function () {
              window.__badiLoadN = (window.__badiLoadN || 0) + 1;
              var s = document.getElementById("__badiLoadSec");
              if (s) s.textContent = window.__badiLoadN + "s";
            }, 1000);
          }
          /* v3.0.51: حلقة إعادة تشغيل حركة الشعار الأصلية — خدعة شاشة البداية
             نفسها (إزالة play ثم reflow ثم إعادتها) كل 2.2 ثانية فتبقى الحركة
             الأصلية تدور طوال التحميل بلا أي حركة إضافية */
          if (!window.__badiCndTimer) {
            var __cndRep = function () {
              var c = document.querySelector(".__badiCnd");
              if (!c) return;
              c.classList.remove("play");
              void c.getBoundingClientRect();
              c.classList.add("play");
            };
            __cndRep();
            window.__badiCndTimer = setInterval(__cndRep, 2200);
          }
        } else if (window.__badiLoadTimer) {
          clearInterval(window.__badiLoadTimer);
          window.__badiLoadTimer = null;
        }
        if (!on && window.__badiCndTimer) {
          clearInterval(window.__badiCndTimer);
          window.__badiCndTimer = null;
        }
        ov.style.display = on ? "flex" : "none";
      } catch (e) {}
    },
    pushTick: function (c) {
      try {
        var pr = window.__badiPrimary ? window.__badiPrimary() : null;
        if (!pr) return;
        /* v3.0.5: التطبيع أولًا ثم الفحص — الشمعة الخلفية بصيغة الاستوديو
           {t,o,h,l,c} والفحص القديم كان على c.time قبل التحويل فيعود دائمًا
           ولا يتحرك السعر الحي داخل الشمعة (أمر المالك: «يجب ان يتحرك») */
        if (!c) return;
        var k = norm1(Object.assign({}, c));
        if (k.time === undefined || k.time === null) return;   /* تيك فارغ — لا شموع بعد */
        if (!pr.dataArr.length) pr.dataArr = [k];
        else {
          var last = pr.dataArr[pr.dataArr.length - 1];
          /* v3.0.23 (3): لا رجوع للخلف داخل الصفحة أيضًا — تيك أقدم من آخر
             شمعة يُهمل، ونفس الشمعة: open ثابت كما رُسم أول مرة والقمة/القاع
             لا تتراجع */
          if (k.time < last.time) return;             /* تيك أقدم من آخر شمعة — تجاهل */
          if (k.time === last.time) {                 /* نفس الشمعة: open ثابت، والقمة/القاع لا تتراجع */
            k.o = k.open = (last.o !== undefined && last.o !== null ? last.o : k.open);
            k.h = k.high = Math.max(k.h, last.h);
            k.l = k.low  = Math.min(k.l, last.l);
          }
          if (k.time > last.time) {
            pr.dataArr.push(k);
            /* v3.0.20: السقف القديم 1500/1200 كان يضرب نافذة فريم 5S (2000 شمعة) —
               عند كل لفّ 5 ثوانٍ كانت المصفوفة تُقص إلى 1200 بينما الشارت يحمل
               2001. السقف الجديد أعلى من أعمق نافذة في التطبيق (5S=2000) بهامش */
            if (pr.dataArr.length > 2400) pr.dataArr = pr.dataArr.slice(-2000);
          } else pr.dataArr[pr.dataArr.length - 1] = k;
        }
        pr.chart.update(k);
        /* v3.0.23 (3): المؤشرات مرة واحدة لكل إطار رسم بدل كل تيك — تخفيف الحمل */
        if (!window.__sigRaf) window.__sigRaf = requestAnimationFrame(function () {
          window.__sigRaf = 0; runSignals();
        });
      } catch (e) { console.log("BADI::dbg pushTick ERR " + e); }
    },
    setLive: function (on) {
      /* The live feed always runs now (user request) — it stays enabled no matter what arrives */
      live = true;
    },
    /* ═══ v3.0.28 — شموع العملات الأخرى وصلت من محرك التطبيق (Indicators.data) ═══
       التطبيق يجلب بالتسلسل (طلب واحد نشط ثم الذي بعده) — الرد يُخزَّن في الكاش
       والمؤشر يلتقطه في نداء calculate التالي تلقائيًا، ثم يُعاد تشغيل المؤشرات
       فورًا حتى تُرسم بنفس اللحظة. */
    indData: function (p) {
      try {
        p = (typeof p === "string") ? JSON.parse(p) : (p || {});
        var D = window.__BADI_INDDATA;
        if (!D) return;
        var key = String(p.key || "");
        if (p.ok && Array.isArray(p.candles)) {
          D.cache[key] = { candles: p.candles, at: Date.now() };
          if (Object.keys(D.cache).length > 120) {
            var ks = Object.keys(D.cache);
            for (var i = 0; i < ks.length - 120; i++) delete D.cache[ks[i]];
          }
        } else {
          D.cache[key] = { err: String(p.error || "unavailable"), at: Date.now() };
        }
        if (D.pending[key]) delete D.pending[key];
        if (D.active === key) D.active = null;
        /* المضخة: الطلب التالي — «عندما يجلب واحدة يذهب الى الاخرى» */
        if (!D.active && D.queue.length) {
          D.active = D.queue.shift();
          var parts = D.active.split("|");
          send("datareq", JSON.stringify({ key: D.active, sym: parts[0],
               tf: Number(parts[1]), n: Number(parts[2]) }));
        }
        /* أعد تشغيل المؤشرات فورًا: الخطوط تحسب من calculate() — مع الشموع
           الجديدة تُرسم في نفس اللحظة (نفس نمط setCandles/pushTick) */
        try { (typeof panes !== "undefined" && panes || []).forEach(function (pn) {
          if (pn && pn.chart && pn.dataArr && pn.dataArr.length) {
            try { pn.chart.setData(pn.dataArr); } catch (e2) {}
          }
        }); } catch (e) {}
        try { runSignals(); } catch (e) {}
      } catch (e) {}
    },
    log: function (kind, text) { log(kind, text); },
    setSigHidden: function (off) { try { setSigHidden(!!off); } catch (e) {} },
    toggleEditor: function () {
      editorOpen = !editorOpen;
      renderEdToggle(); applyEdW();
      window.dispatchEvent(new Event("resize"));
    },
    openFile: function (id) { openFile(id); },
    runFile: function (id) { runFile(id); },
    stopFile: function (id) { toggleFile(id); },
    deleteFile: function (id) { deleteFile(id); },
    /* Add an indicator from the indicators page to the chart by name (user request) */
    openRun: function (name) {
      try {
        var nm = String(name || "").toLowerCase();
        var f = files.find(function (x) { return String(x.fileName || "").toLowerCase() === nm && x.kind !== "badi"; });
        if (!f) return "no:" + name;
        /* User request: the add-to-chart button adds the indicator and runs it immediately —
           it never opens the editor */
        runFile(f.id, true);
        return "ok";
      } catch (e) { return "err"; }
    },
    /* Chart screenshot data for the thumbnail — returned by the desktop via webCall (safer than the bridge for large data).
       user request: the indicator shot must be clean of other indicators even if they run — every other indicator
       on the host chart is hidden, a full shot is captured, then everything is restored in the same frame */
    thumbData: function (name) {
      var NM = String(name || "").toLowerCase();
      var f = null;
      try {
        f = files.find(function (x) { return String(x.fileName || "").toLowerCase() === NM && x.kind !== "badi"; });
      } catch (e) {}
      /* The chart actually hosting the indicator — not necessarily the active panel */
      var host = null;
      if (f && f.id) {
        panes.forEach(function (p) {
          if (host || !p.chart || !p.chart.activeIndicators) return;
          try { if (p.chart.activeIndicators.has(f.id)) host = p.chart; } catch (e) {}
        });
      }
      if (!host) { try { host = aChart() || (panes[0] && panes[0].chart) || null; } catch (e) {} }
      var cv = host && host.canvas ? host.canvas : (window.__badiShotCanvas ? window.__badiShotCanvas() : null);
      if (!cv || cv.width < 60) return "";
      /* Hide every other indicator before the shot (even if they are running) */
      var hidden = [];
      try {
        Array.from(host.activeIndicators).forEach(function (id) {
          if (f && id === f.id) return;
          var s = host.indicatorStates ? host.indicatorStates.get(id) : null;
          if (s && s.visible !== false) { host.setIndicatorVisible(id, false); hidden.push(id); }
        });
        host.render(performance.now());   /* a synchronous redraw without the hidden indicators */
      } catch (e) {}
      /* A full sharp high-resolution shot (user request — resolution raised): a real redraw at
         doubled resolution on the chart own backing instead of scaling the image, then the resolution is restored */
      var url = "";
      var d0 = (typeof host.dpr === "number" && host.dpr > 0) ? host.dpr : 1;
      try {
        host.dpr = Math.min(3, d0 * 2);
        host.render(performance.now());
        url = window.__badiGLComposite(cv).toDataURL("image/jpeg", 0.95);
      } catch (e) {
        try {
          var w = 2200, h = Math.max(200, Math.round(w * cv.height / Math.max(1, cv.width)));
          var off = document.createElement("canvas");
          off.width = w; off.height = h;
          var cx = off.getContext("2d");
          cx.imageSmoothingEnabled = true;
          cx.imageSmoothingQuality = "high";
          cx.drawImage(window.__badiGLComposite(cv), 0, 0, w, h);
          url = off.toDataURL("image/jpeg", 0.95);
        } catch (e2) {}
      }
      /* Restore the resolution and every indicator as they were immediately */
      try { host.dpr = d0; } catch (e) {}
      hidden.forEach(function (id) { try { host.setIndicatorVisible(id, true); } catch (e) {} });
      try { host.render(performance.now()); } catch (e) {}
      return url;
    },
    /* Retry the thumbnail shot if the first one fails — up to 5 attempts then stop
       (user request: the indicator name must get its image even if the first attempt fails) */
    thumbRetry: function (name) {
      try {
        var key = String(name || "").toLowerCase();
        __thumbTries[key] = (__thumbTries[key] || 0) + 1;
        if (__thumbTries[key] > 5) return;
        delete __thumbSent[key];
        var f = files.find(function (x) { return String(x.fileName || "").toLowerCase() === key; });
        if (f && f.kind !== "tool") scheduleThumbCapture(f.fileName, f.kind, f);
      } catch (e) {}
    },
    addFile: function (fj) {
      try {
        if (!fj || !fj.id) return;
        for (var i = 0; i < files.length; i++) if (files[i].id === fj.id) return;
        var f = { id: fj.id, fileName: fj.fileName, kind: fj.kind || "indicator",
                  code: fj.code || "", enabled: false, createdAt: Date.now() };
        files.push(f);
        /* User request: adding a library indicator runs nothing automatically — it stays off until the user presses ▶ Run */
        openFile(f.id);
        scheduleSave();
      } catch (e) {}
    },
    /* BADI: run an encrypted indicator internally — the code never shows to the user (user request) */
    loadHidden: function (fj) {
      try { loadHiddenIndicator((typeof fj === "string") ? JSON.parse(fj) : fj); } catch (e) {}
    },
    setFiles: function (list) {
      /* Push the file list from the app (after syncing the BadiCharts folder) — preserving unsaved edits */
      try {
        var arr = (typeof list === "string") ? JSON.parse(list) : (list || []);
        if (arr && Array.isArray(arr.files)) arr = arr.files;
        if (!Array.isArray(arr)) return;
        var incoming = arr.filter(function (f) { return f && typeof f.id === "string"; });
        if (!incoming.length) return;
        var dirtyCode = {};
        dirtyIds.forEach(function (id) { var f = findFile(id); if (f) dirtyCode[id] = f.code; });
        /* v3.0.83 (أمر المالك: «لا نجد ولا مؤشر شغال مهما كان»): حالة التشغيل
           لا تأتي من القائمة المدفولة أبدًا — فقط ما شغّله المستخدم بنفسه
           بـ ▶ خلال هذه الجلسة يبقى شغّالًا؛ الملف الجديد يصل متوقفًا دائمًا.
           مزامنة المجلد لا تشغّل مؤشرًا ولا توقف مؤشرًا. */
        var __live = {};
        files.forEach(function (x) { if (x && x.id) __live[x.id] = !!x.enabled; });
        files = incoming.map(function (f) {
          return { id: f.id, fileName: f.fileName, kind: f.kind || "indicator",
                   code: (dirtyCode[f.id] !== undefined) ? dirtyCode[f.id] : (f.code || ""),
                   enabled: __live[f.id] === true,
                   onChart: f.onChart === true,
                   createdAt: f.createdAt || Date.now() };
        });
        if (activeId && !files.some(function (x) { return x.id === activeId; }))
          activeId = files.length ? files[0].id : null;
        renderTabs(); renderEdBar(); renderCodeArea();
      } catch (e) {}
    },
    /* Remote control command from the paid-indicator developer via his server (user request):
       enable/disable only — nothing else, and no access to files or the key through this channel */
    remoteSet: function (o) {
      try {
        o = (typeof o === "string") ? JSON.parse(o) : (o || {});
        var want = String(o.name || "").toLowerCase();
        var on = !!o.on;
        var f = files.find(function (x) { return String(x.fileName || "").toLowerCase() === want && x.kind !== "badi"; });
        if (!f) return "no";
        if (!on && f.enabled) toggleFile(f.id);
        else if (on && !f.enabled) runFile(f.id, true);
        return "ok";
      } catch (e) { return "err"; }
    },
    pyMeta: function (id, meta, fileName) {
      try { pyRegister(id, meta || {}, fileName || ""); } catch (e) {}
    },
    setPy: function (id, series, range) {
      try {
        if (typeof series === "string") { try { series = JSON.parse(series); } catch (e) { series = null; } }
        if (typeof range === "string") { try { range = JSON.parse(range); } catch (e) { range = null; } }
        if (!PY[id]) pyRegister(id, { label: id, type: "overlay" }, id);
        PY[id].values = series;
        PY[id].range = range;
        forceRecalc();
        setTimeout(forceRecalc, 30);   // a second redraw after the new candle is actually drawn
      } catch (e) {}
    },
    pyError: function (id, err) {
      try {
        var f = findFile(id);
        if (f) { f.enabled = false; scheduleSave(); renderTabs(); renderRunBtn(); }
        if (PY[id] && window.__badiPCH()) { window.__badiPCH().removeIndicator(id); delete PY[id]; }
        log("err", (f ? f.fileName : id) + ": " + err);
      } catch (e) {}
    },
    pyRemove: function (id) {
      try { if (PY[id] && window.__badiPCH()) { window.__badiPCH().removeIndicator(id); delete PY[id]; } } catch (e) {}
    },
    shot: function () {
      /* Chart screenshot at higher resolution (user request): a temporary doubled-resolution redraw then
         export and restore the original resolution — used by the camera button and Telegram attachments */
      try {
        var ch = (typeof aChart === "function") ? aChart() : null;
        var cv = ch && ch.canvas ? ch.canvas : (window.__badiShotCanvas ? window.__badiShotCanvas() : document.getElementById("chartCanvas"));
        if (!cv) return "";
        var d0 = (typeof ch.dpr === "number" && ch.dpr > 0) ? ch.dpr : 1;
        try { ch.dpr = Math.min(3, d0 * 2); ch.render(performance.now()); } catch (e) {}
        var out = "";
        try { out = window.__badiGLComposite(cv).toDataURL("image/png"); } catch (e) {}
        try { ch.dpr = d0; ch.render(performance.now()); } catch (e) {}
        return out;
      } catch (e) { return ""; }
    },
    scriptShotData: function (id) {
      /* The desktop pulls the image a script captured (large data through webCall — the safe path);
         each parked image is handed over once then deleted — nothing lingers in the page */
      try {
        var s = window.__BADI_SCRIPT_SHOTS__ || {};
        var u = s[id] || "";
        delete s[id];
        return u;
      } catch (e) { return ""; }
    },
    sigResult: function (r) { try { if (window.__badiSigResult) window.__badiSigResult(r); } catch (e) {} },
    rescale: function () { rescaleNow(0); },
    /* Fixed user ID BADI-XXXX-XXXX-XXXX — shown in the bottom bar (user request) */
    setUserId: function (id) {
      try {
        window.__BADI_UID__ = String(id || "");
        var el = document.getElementById("stUid");
        if (el) el.textContent = window.__BADI_UID__;
      } catch (e) {}
    },
    setTheme: function (t) { try { applyAppTheme(t); } catch (e) {} }
  };
}

window.addEventListener("resize", function () { rescaleNow(0); });
document.addEventListener("visibilitychange", function () { if (!document.hidden) rescaleNow(0); });

function whenChart(cb, tries) {
  if (window.__BADI_CHART && typeof window.__BADI_CHART.setData === "function") { cb(); return; }
  if ((tries || 0) > 120) return;
  setTimeout(function () { whenChart(cb, (tries || 0) + 1); }, 60);
}

/* ---- Recalculate the price scale when the page becomes visible ----
   the first setData may arrive while the page is hidden (login screen) so the range is computed on a zero-width canvas —
   we re-run setData once only when the range is degenerate and the page is visible (for every panel). */
function rescaleNow(tries) {
  try {
    if (!window.__badiPaneState || !window.__badiPaneState().n) return;
    var pending = false;
    for (var i = 0; i < panes.length; i++) {
      var p = panes[i];
      var cv = p.cv;
      if (!cv || cv.clientWidth < 50 || cv.clientHeight < 50) { pending = true; continue; }
      var pr = p.chart.priceScale && p.chart.priceScale._priceRange;
      var degenerate = !pr || pr.min === pr.max || (pr.min === -1 && pr.max === 1);
      if (degenerate && p.dataArr && p.dataArr.length) p.chart.setData(p.dataArr);
    }
    if (pending && (tries || 0) < 25) {
      setTimeout(function () { rescaleNow((tries || 0) + 1); }, 120);
    }
  } catch (e) {}
}

document.addEventListener("DOMContentLoaded", function () {
  patchIndicatorEnv();
  augmentIndicators();
  whenChart(function () {
    defineBadiApp();
    /* Readiness first so the host opens the webCall gate before the rest of the messages */
    console.log("BADI::ready 1");
    /* v3.0.6 (أمر المالك الحرفي: «يضغط عليها كان مستخدم ضغط عليه وفتحها»): الإقلاع
       يضغط العملة الافتراضية فعليًا — نفس مسار النقرة بالحرف: badiSend("asset")
       → backend.switch في بايثون → سحب الشموع + candlesChanged.emit → syncFull
       → الشارت يُفتح ويبدأ الجلب دون أي نقر يدوي. وبعد إعادة تحميل الصفحة
       (شفاء العارض) إن كانت شموع العملة الحالية وصلت فلا ضغط — لا سحب للمستخدم
       من عملته. */
    setTimeout(function () {
      try {
        var pr = window.__badiPrimary ? window.__badiPrimary() : null;
        if (pr && pr.dataArr && pr.dataArr.length) return;
        if (typeof CUR_ASSET === "string" && CUR_ASSET && typeof openAssetChart === "function") openAssetChart(CUR_ASSET);
      } catch (e) {}
    }, 60);
    /* v3.0.11: الضغطة الواحدة قد تسبق جهوزية اللوحات أو تضيع بعد إعادة تحميل
       الصفحة — تعيد المحاولة حتى تظهر شموع اللوحة (أو ~60 ثانية) وبنفس العملة
       الحالية دون سرقة عملة المستخدم، وتضيء البطاقة في كل مرور */
    var __bootTries = 0;
    var __bootPress = setInterval(function () {
      try {
        __bootTries++;
        var pr2 = window.__badiPrimary ? window.__badiPrimary() : null;
        if (pr2 && pr2.dataArr && pr2.dataArr.length) { clearInterval(__bootPress); return; }
        if (__bootTries > 40) { clearInterval(__bootPress); return; }
        if (typeof CUR_ASSET === "string" && CUR_ASSET && typeof openAssetChart === "function") openAssetChart(CUR_ASSET);
      } catch (e) {}
    }, 1500);
    reportFiles();
    for (var i = 0; i < files.length; i++) {
      var f = files[i];
      if (f.kind === "py" && f.enabled && !PY_STARTED[f.id]) {
        PY_STARTED[f.id] = 1;
        send("runpy", { id: f.id, fileName: f.fileName, code: f.code });
      }
    }
  });
});
})();
</script>"""


# ==============================================================================
# ==============================================================================
# ===== ثوابت التطبيق من m62 (نقل حرفي — المرحلة 12) =====
# ==============================================================================
TFS = [("5s", 5), ("10s", 10), ("15s", 15), ("30s", 30), ("1m", 60), ("5m", 300),
       ("10m", 600), ("15m", 900), ("30m", 1800), ("1H", 3600), ("4H", 14400)]

APP_TFS = {"5s": 5, "10s": 10, "15s": 15, "30s": 30, "1m": 60, "5m": 300, "10m": 600,
           "15m": 900, "30m": 1800, "1H": 3600, "4H": 14400}
APP_CANDLE_LIMIT = 700          # قرار المالك: الوضع الافتراضي لكل فريم 700 شمعة

def _flag_uri(body):
    """Small SVG flag (drawn on every system without relying on emoji fonts)."""
    svg = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 20 14">' + body
           + '<rect x="0.4" y="0.4" width="19.2" height="13.2" rx="2" fill="none"'
             ' stroke="rgba(128,128,128,.35)" stroke-width="0.8"/></svg>')
    return "data:image/svg+xml;utf8," + urllib.parse.quote(svg)

FLAGS = {
    "USD": '<rect width="20" height="14" fill="#b22234"/><path d="M0 2.6h20M0 5.8h20M0 9h20M0 12.2h20" stroke="#fff" stroke-width="1.2"/><rect width="9.5" height="7.6" fill="#3c3b6e"/>',
    "EUR": '<rect width="20" height="14" fill="#2b4bd7"/><circle cx="10" cy="7" r="3.1" fill="none" stroke="#f8d33e" stroke-width="1.2" stroke-dasharray="1.15 1.32"/>',
    "GBP": '<rect width="20" height="14" fill="#012169"/><path d="M0 0l20 14M20 0L0 14" stroke="#fff" stroke-width="2.6"/><path d="M0 0l20 14M20 0L0 14" stroke="#c8102e" stroke-width="1.1"/><path d="M10 0v14M0 7h20" stroke="#fff" stroke-width="4.2"/><path d="M10 0v14M0 7h20" stroke="#c8102e" stroke-width="2.2"/>',
    "JPY": '<rect width="20" height="14" fill="#f4f4f4"/><circle cx="10" cy="7" r="3.4" fill="#bc002d"/>',
    "AUD": '<rect width="20" height="14" fill="#012169"/><path d="M0 0l8 5.6M8 0L0 5.6" stroke="#fff" stroke-width="1.3"/><path d="M4 0v5.6M0 2.8h8" stroke="#fff" stroke-width="1.9"/><path d="M4 0v5.6M0 2.8h8" stroke="#c8102e" stroke-width="0.9"/><circle cx="14.5" cy="4.5" r="1" fill="#fff"/><circle cx="16" cy="8.5" r="1" fill="#fff"/><circle cx="13" cy="10.5" r="0.9" fill="#fff"/>',
    "CAD": '<rect width="20" height="14" fill="#f4f4f4"/><rect width="5" height="14" fill="#d80621"/><rect x="15" width="5" height="14" fill="#d80621"/><path d="M10 3l2.4 4.2-2.4 4-2.4-4z" fill="#d80621"/>',
    "CHF": '<rect width="20" height="14" fill="#da291c"/><path d="M10 3.6v6.8M6.6 7h6.8" stroke="#fff" stroke-width="2.1"/>',
    "NZD": '<rect width="20" height="14" fill="#012169"/><path d="M0 0l8 5.6M8 0L0 5.6" stroke="#fff" stroke-width="1.2"/><path d="M4 0v5.6M0 2.8h8" stroke="#fff" stroke-width="1.7"/><path d="M4 0v5.6M0 2.8h8" stroke="#c8102e" stroke-width="0.8"/><circle cx="14.5" cy="5" r="1" fill="#c8102e"/><circle cx="16" cy="9.5" r="1" fill="#c8102e"/>',
    "PKR": '<rect width="20" height="14" fill="#01411c"/><rect width="5" height="14" fill="#f4f4f4"/><circle cx="12" cy="7" r="3" fill="#f4f4f4"/><circle cx="13.2" cy="6.2" r="2.6" fill="#01411c"/>',
    "BRL": '<rect width="20" height="14" fill="#009c3b"/><path d="M10 2.2l7 4.8-7 4.8-7-4.8z" fill="#f8d33e"/><circle cx="10" cy="7" r="2.1" fill="#002776"/>',
    "INR": '<rect width="20" height="14" fill="#f93"/><rect y="4.67" width="20" height="4.66" fill="#f4f4f4"/><rect y="9.33" width="20" height="4.67" fill="#128807"/><circle cx="10" cy="7" r="1.5" fill="none" stroke="#008" stroke-width="0.7"/>',
    "TRY": '<rect width="20" height="14" fill="#e30a17"/><circle cx="8" cy="7" r="3.1" fill="#f4f4f4"/><circle cx="8.9" cy="7" r="2.5" fill="#e30a17"/><path d="M13.2 7l2.2-0.7-1.4 1.9 0.1-2.3 1.3 1.9z" fill="#f4f4f4"/>',
    "BTC": '<rect width="20" height="14" fill="#f7931a"/><text x="10" y="10.6" font-size="9.5" font-weight="bold" text-anchor="middle" fill="#fff" font-family="Arial,sans-serif">\u20bf</text>',
    "ETH": '<rect width="20" height="14" fill="#454a75"/><path d="M10 1.8l4.2 5.4L10 9.8 5.8 7.2z" fill="#f4f4f4" fill-opacity="0.92"/><path d="M10 10.9l4.2-2.7L10 12.4l-4.2-4.2z" fill="#f4f4f4" fill-opacity="0.6"/>',
    "XAU": '<rect width="20" height="14" fill="#3d3325"/><path d="M3.4 10l1.5-2.8h2.9l1.5 2.8z" fill="#e8b923"/><path d="M10.7 10l1.5-2.8h2.9l1.5 2.8z" fill="#f6cf3f"/>',
    "DZD": '<rect width="20" height="14" fill="#006233"/><rect x="10" width="10" height="14" fill="#f4f4f4"/><circle cx="10" cy="7" r="3.2" fill="none" stroke="#d21034" stroke-width="1.4"/><path d="M10 4.6l.7 1.5 1.6.18-1.2 1.1.33 1.6-1.43-.8-1.43.8.33-1.6-1.2-1.1 1.6-.18z" fill="#d21034"/>',
}

def asset_flag(name):
    """Flag of the first currency in the pair as a data-URI (BTC/ETH/XAU have their own icons)."""
    base = name.split("/")[0]
    return _flag_uri(FLAGS[base]) if base in FLAGS else ""


# ===== WEB BRIDGE SHIM (نسخة الويب من جسر QML: app:// → fetch) =====
# نفس جدول أوامر QML حرفيًا (27440..27500 في m62) — الأوامر تذهب لـ/api/bridge/<cmd>
# ==============================================================================
WEB_BRIDGE_SHIM = r"""<script>
(function () {
  /* ---- الصفحة → بايثون: window.__badiSend(cmd, arg) — نفس نداءات QML ---- */
  window.__badiSend = function (cmd, arg) {
    try {
      var url = "/api/bridge/" + encodeURIComponent(String(cmd || ""));
      fetch(url, { method: "POST",
                   headers: { "Content-Type": "text/plain" },
                   body: String(arg === undefined ? "" : arg) }).catch(function () {});
    } catch (e) {}
  };
  /* ready — أول إشارة من الصفحة بعد التحميل (نفس app://ready في QML) */
  window.__badiSend("ready", "1");

  /* ---- بايثون → الصفحة: نفس استدعاءات webCall في QML، تسحبًا من /api/bridge/state ---- */
  var __lastState = null;
  function __jsEscape(s) {
    return JSON.stringify(String(s === undefined || s === null ? "" : s));
  }
  function applyState(st) {
    if (!st || !st.ok) return;
    var full = false;
    if (!__lastState) full = true;                                   /* syncFull الأول */
    else if (st.count !== __lastState.count) full = true;            /* onCandlesChanged → syncFull */
    var rolled = __lastState && st.rollSeq > (__lastState.rollSeq || 0);   /* onCandleRolledNow */
    var tick = st.tickJson && st.tickJson !== "{}" &&
               (!__lastState || st.tickSeq > (__lastState.tickSeq || 0));  /* pushTick كل ثانية */
    try {
      if (st.qxState !== (__lastState ? __lastState.qxState : null)) {
        window.__BADI_QX_STATE__ = String(st.qxState || "noserver");
        if (window.__badiRefreshEmpty) window.__badiRefreshEmpty();
      }
      if (full) {
        try { window.__badiApp.setBoard(st.boardJson || "[]"); } catch (e) {}
        try { window.__badiApp.setAssets(st.addedJson || "[]"); } catch (e) {}
        try { window.__badiApp.setUserId(st.userId || ""); } catch (e) {}
        try { window.__badiApp.setMarket({ label: st.assetLabel, tf: st.tfLabel,
                                           tfMs: st.tfSec * 1000, dec: st.dec }); } catch (e) {}
      }
      if (full || rolled) {
        /* setLoading — نفس شرط QML: متصل وبلا شموع أو تحميل فريم قيد الانتظار */
        var loading = ((st.qxState === "online" || st.qxState === "lost") &&
                       (st.tfLoading || st.count < 1));
        try { window.__badiApp.setLoading(loading); } catch (e) {}
      }
      if (rolled && st.count > 0) {
        try { window.__badiApp.setCandlesLive(st.candlesJson || "[]"); } catch (e) {}
      } else if (full && st.count > 0) {
        try { window.__badiApp.setCandles(st.candlesJson || "[]"); } catch (e) {}
      } else if (full) {
        try { window.__badiApp.setCandles("[]"); } catch (e) {}
      }
      if (tick) {
        try { window.__badiApp.pushTick(JSON.parse(st.tickJson)); } catch (e) {}
      }
      if (st.live !== (__lastState ? __lastState.live : null)) {
        try { window.__badiApp.setLive(!!st.live); } catch (e) {}
      }
    } catch (e) {}
    __lastState = st;
  }
  function pollState() {
    try {
      fetch("/api/bridge/state", { cache: "no-store" })
        .then(function (r) { return r.json(); })
        .then(applyState).catch(function () {});
    } catch (e) {}
  }
  /* ── التيك الحي السريع (المرحلة 13): نفس pushTick في QML (27401) ──
     استطلاع خفيف كل 120ms — شمعة واحدة مدمجة، السعر الحي يتحرك مع كل
     تيك يصل (بلا إعادة رسم كاملة — مثل التطبيق حرفيًا). */
  var __lastTickSeq = 0;
  function pollTick() {
    try {
      fetch("/api/bridge/tick", { cache: "no-store" })
        .then(function (r) { return r.json(); })
        .then(function (tk) {
          try {
            if (!tk || !tk.t) return;
            if (tk.seq === __lastTickSeq) return;      /* لا تغيير — لا سبام */
            __lastTickSeq = tk.seq;
            window.__badiApp.pushTick({
              t: tk.t, o: tk.o, h: tk.h, l: tk.l, c: tk.c, v: tk.v
            });
          } catch (e) {}
        }).catch(function () {});
    } catch (e) {}
  }
  setInterval(pollState, 1000);
  setInterval(pollTick, 120);
  pollState();
  pollTick();
})();
</script>"""


# ==============================================================================
# ===== WEB ENGINE MIRROR — مرآة حالة Backend في m62 (دفع QML webCall) =====
# ==============================================================================
_web_lock = threading.RLock()
_web_state = {
    "asset": "",           # assetLabel — الاسم المعروض
    "tf": "1m",            # tfLabel
    "dec": 5,
    "live": False,
    "qxState": "noserver",
    "candles": [],         # شموع {t,o,h,l,c,v} — نفس صيغة candlesJson
    "board": [],           # لوحة {name,payout,open,flag,flag2,code}
    "added": [],           # العملات المضافة للشريط
    "userId": "",
    "load_pending": False, # tfLoading
    "roll_seq": 0,         # عداد لفّ الشمعة (onCandleRolledNow)
    "tick_seq": 0,
    "last_push_count": -1,
    "boot_sent": False,
}

def _web_mirror_state_json():
    """صورة الحالة للصفحة — نفس ما يدفعه QML syncFull + الأحداث الأحادية."""
    with _web_lock:
        candles = list(_web_state["candles"])
        return json.dumps({
            "ok": True,
            "qxState": _web_state["qxState"],
            "assetLabel": _web_state["asset"],
            "tfLabel": _web_state["tf"],
            "tfSec": dict(TFS).get(_web_state["tf"], 60),
            "dec": _web_state["dec"],
            "count": len(candles),
            "live": _web_state["live"],
            "tfLoading": bool(_web_state["load_pending"] and not candles),
            "candlesJson": json.dumps(candles, separators=(",", ":")),
            "tickJson": json.dumps(candles[-1], separators=(",", ":")) if candles else "{}",
            "tickSeq": _web_state["tick_seq"],
            "rollSeq": _web_state["roll_seq"],
            "boardJson": json.dumps(_web_state["board"], ensure_ascii=False),
            "addedJson": json.dumps(_web_state["added"], ensure_ascii=False),
            "userId": _web_state["userId"],
        }, separators=(",", ":"))


def _web_engine_note_candles():
    """قفزة عدد الشموع (onCandlesChanged في QML) — القافلة تمر كما هي:
    الصفحة تقرأ العدد من الحالة وتنفذ syncFull عند تغيّره."""
    with _web_lock:
        _web_state["tick_seq"] += 1


def _web_engine_note_roll():
    """لفّ الشمعة (onCandleRolledNow في QML): إشارة أحادية — setCandlesLive."""
    with _web_lock:
        _web_state["roll_seq"] += 1


def _web_engine_note_tick():
    """تكة ثانية (lastTickJson في QML): pushTick بلا إعادة تسلسل المصفوفة."""
    with _web_lock:
        _web_state["tick_seq"] += 1


def _web_engine_set_qx_state(state):
    """حالة سرفر الشموع (onQxStateChanged): تدفع فورًا للصفحة مع syncFull."""
    with _web_lock:
        if _web_state["qxState"] != str(state):
            _web_state["qxState"] = str(state)
            _web_state["tick_seq"] += 1


def _web_engine_set_board(board):
    """اللوحة من المنصة (onBoardChanged): تُستبدل كاملة."""
    with _web_lock:
        _web_state["board"] = list(board or [])
        _web_state["tick_seq"] += 1


def _web_engine_set_candles(candles, rolled=False):
    """شموع جديدة من المحرك (candlesChanged + CandleRolledNow).
    rolled=True → لفّ شمعة (setCandlesLive)، وإلا قفزة عدد (syncFull عبر العدّ)."""
    with _web_lock:
        _web_state["candles"] = [dict(c) for c in (candles or [])]
        _web_state["tick_seq"] += 1
        if rolled:
            _web_state["roll_seq"] += 1
        if _web_state["load_pending"] and _web_state["candles"]:
            _web_state["load_pending"] = False


def _web_engine_set_market(asset_label, tf_label, dec):
    """تغيير العملة/الفريم (setMarket)."""
    with _web_lock:
        _web_state["asset"] = str(asset_label or "")
        _web_state["tf"] = str(tf_label or "1m")
        _web_state["dec"] = int(dec or 5)


def _web_engine_set_live(on):
    with _web_lock:
        _web_state["live"] = bool(on)


def _web_resolve_board_name(name):
    """_resolve_board_name من m62: حرفي → طبيعي → كود — عبر لوحة المحرك."""
    n = str(name or "").strip()
    if not n:
        return None
    with _web_lock:
        board = list(_web_state["board"])
    for row in board:
        if str(row.get("name", "")).strip() == n:
            return n
    # مطابقة عرضية: EURUSD_otc ↔ EURUSD-OTC ↔ EURUSD (OTC)
    def _norm(s):
        return (str(s or "").upper().replace(" ", "").replace("/", "")
                .replace("-OTCQ", "_OTC").replace("-OTC", "_OTC").replace("(", "").replace(")", ""))
    target = _norm(n)
    for row in board:
        if _norm(row.get("name")) == target or _norm(row.get("code")) == target:
            return str(row.get("name", ""))
    return None


def _web_switch(asset, tf):
    """switch(asset, tf) من m62 حرفيًا (23087): حلّ الاسم عبر اللوحة، اقبل الفريم
    من TFS فقط، واطلب الجلب on-demand من المحرك نفسه (BRIDGE.app_switch)."""
    resolved = _web_resolve_board_name(asset)
    if resolved:
        with _web_lock:
            _web_state["asset"] = resolved
    with _web_lock:
        tf = str(tf) if tf in dict(TFS) else _web_state["tf"]
        _web_state["tf"] = tf
        row_code = None
        for row in _web_state["board"]:
            if str(row.get("name", "")) == _web_state["asset"]:
                row_code = str(row.get("code", "") or "")
                break
        online = _web_state["qxState"] in ("online", "lost")
        # v3.0.62: كل تبديل مع اتصال حي = تحميل قيد الانتظار حتى وصول شموع الفريم
        _web_state["load_pending"] = bool(online)
        _web_state["candles"] = []
        _web_state["roll_seq"] += 1
        _web_state["tick_seq"] += 1
    if online and row_code:
        # نفس ما يفعله _ldis_run("switch") في m62: on-demand للعملة + طلب الفريم.
        # العملة بلا مخزن بعد → on-demand أولاً (يبدأ البث والتاريخ)؛
        # ثم طلب فريم عبر طابور الخلفية (700 شمعة افتراضيًا — APP_CANDLE_LIMIT).
        try:
            have_m1 = False
            try:
                pair_key = _web_pair_name(row_code)
                with _web_candle_lock:
                    have_m1 = bool(_web_candle_store.get(pair_key, {}).get("candles"))
            except Exception:
                pass
            tf_sec = int(APP_TFS.get(str(tf), 60))
            days = max(1, min(30, (APP_CANDLE_LIMIT * tf_sec) // 86400 + 1))
            if not have_m1:
                _request_on_demand_asset(row_code)
            if tf_sec != 60:
                if _ensure_tf_bg_worker():
                    with _TF_BG_LOCK:
                        st = _TF_BG_STATE.setdefault(row_code, {})
                        st["requested"] = True
                        st.setdefault(str(tf_sec), {}).update(
                            {"status": "queued", "candles": 0, "days": days})
                    try:
                        _TF_BG_QUEUE.put_nowait((row_code, tf_sec, days))
                    except Exception:
                        pass
        except Exception as e:
            logmsg(f"[studio-switch] {e}")
    return {"ok": True, "asset": _web_state["asset"], "tf": tf}


# ==============================================================================
# ===== CHART-ONLY CSS (المرحلة 13): الشارت فقط — إخفاء كل الصفحات الأخرى =====
# أمر المالك: «لا نريد صفحة المحرر وصفحة المؤشرات ولا صفحة تلجرام ولا صفحة اخرى»
# إخفاء CSS صرف (بلا لمس أي كود صفحة): الأزرار تختفي — مسارات JS لا تعمل أصلًا
# في المتصفح (page/editor يديرها QML في التطبيق فقط)
# ==============================================================================
CHART_ONLY_CSS = """
<style>
/* شريط أعلى: تبقى الفريمات وسهمها فقط — أزرار الصفحات والمجلد والتنزيل تختفي.
   html.embedded بادئة الخصوصية: تغلب قاعدة html.embedded #indBtn الأصلية
   في الصفحة (inline-flex !important) بنفس آلية كاسكاد CSS */
html.embedded #edToggle, html.embedded #indBtn, html.embedded #webTg,
html.embedded #myToolsBtn, html.embedded #ctBtn, html.embedded #dirBtn,
html.embedded #dlCandles { display: none !important; }
/* لوحة المحرر ومقبض تغيير حجمه — مخفيان دائمًا */
html.embedded #editorPane, html.embedded #resizeHandle { display: none !important; }
/* المودالات (محرر جديد / نوع الشموع / أدواتي / تنزيل الشموع) */
html.embedded #newModal, html.embedded #ctModal, html.embedded #myToolsModal,
html.embedded #dlCandlesModal { display: none !important; }
</style>
"""

def build_embedded_html(boot_json, theme_json):
    """The embedded studio page: studio.html + the desktop bridge + the app theme.
    The chart library loads directly from the official CDN link (owner request) — no local copy."""
    html = STUDIO_HTML
    pre = BRIDGE_PRE.replace("__BOOT_JSON__", boot_json.replace("</", "<\\/"))
    pre = pre.replace("__THEME_JSON__", theme_json.replace("</", "<\\/"))
    html = html.replace("<body>", "<body>\n" + pre + CHART_ONLY_CSS, 1)
    html = html.replace("</body>", BRIDGE_POST + "\n" + WEB_BRIDGE_SHIM + "\n</body>", 1)
    return html




# ==============================================================================
# ===== تغذية مرآة الاستوديو من مخازن الشموع (المرحلة 11) =====
# ==============================================================================
# ==============================================================================
# ===== التيك الحي السلس (المرحلة 13) — نفس v3.0.14 في m62 =====
# «تحديث السعر ضعيف … يجب ان يكون بكل تيكس يصل» — كل تيك يصل من الويبسوك
# يُدمج في الشمعة الجارية فورًا ويُدفع للصفحة (pushTick خفيف بلا إعادة رسم).
# الدمج v3.0.23: open مثبت كما رُسم أول مرة، القمة/القاع لا يتراجعان.
# مؤقت الدمج 40ms مثل _flush_tick في m62 — النبضات المتراكمة تُطلق دفعة واحدة.
# ==============================================================================
_studio_tick_lock = threading.RLock()
_studio_tick = {"t": 0, "o": 0, "h": 0, "l": 0, "c": 0, "v": 0, "seq": 0, "ms": 0}
_studio_tick_dirty = False
_studio_last_push_ms = 0


def _studio_live_tick(api_symbol, ts, price):
    """تيك حي وصل من بث العملة — يُدمج في شمعة المرآة الجارية فورًا.
    يستدعيه الخطافان: بث المقياس الأساسي (_web_update_asset مسار التيك)
    وبث الفريمات (_tf_stream_tick) — مرة لكل تيك مثل tick_cb في m62."""
    global _studio_tick_dirty
    try:
        cur_pair, cur_tf = _studio_current_pair()
        if not cur_pair:
            return
        if _web_pair_name(api_symbol) != cur_pair:
            return                      # تيك عملة أخرى — الشارت الحالي لا يتأثر
        price = float(price or 0)
        ts = int(ts or 0)
        if price <= 0 or ts <= 0:
            return
        tf_sec = _TF_SEC_BY_LABEL.get(cur_tf, 60)
        with _web_lock:
            candles = _web_state.get("candles")
        if not candles:
            return
        last = candles[-1]
        w0 = int(last.get("t") or last.get("time") or 0)
        if not w0:
            return
        if not (w0 <= ts < w0 + tf_sec):
            return              # لفّ الشمعة أو تيك خارج النافذة — مسار الشموع يتكفل
        c0 = float(last.get("c") or 0)
        h0 = float(last.get("h") or 0)
        l0 = float(last.get("l") or 0)
        # دمج v3.0.23: الفتح مثبت كما رُسم، القمة/القاع لا يتراجعان
        last["c"] = price
        last["h"] = max(h0, price)
        last["l"] = min(l0, price)
        with _studio_tick_lock:
            _studio_tick_dirty = True
            _studio_tick.update({"t": w0, "o": float(last.get("o") or 0),
                                 "h": float(last["h"]), "l": float(last["l"]),
                                 "c": price, "v": float(last.get("v") or 0),
                                 "ms": int(time.time() * 1000)})
    except Exception:
        pass


def _studio_flush_tick():
    """مؤشر الدمج (نفس _flush_tick 40ms في m62): يُطلق seq مرة واحدة على
    الأكثر كل 40ms حتى لو وصلت تيكات متتالية — pollTick يقرأ التك المراكم."""
    global _studio_tick_dirty, _studio_last_push_ms
    now = time.time() * 1000
    if _studio_tick_dirty and now - _studio_last_push_ms >= 40:
        _studio_tick_dirty = False
        _studio_last_push_ms = now
        with _studio_tick_lock:
            _studio_tick["seq"] += 1
        with _web_lock:
            _web_state["tick_seq"] += 1


def _studio_tick_json():
    """التيك الخفيف للصفحة (نفس lastTickJson في m62): شمعة واحدة فقط."""
    _studio_flush_tick()
    with _studio_tick_lock:
        t = dict(_studio_tick)
    if not t.get("t"):
        return "{}"
    return json.dumps({"t": t["t"], "o": t["o"], "h": t["h"], "l": t["l"],
                       "c": t["c"], "v": t["v"], "seq": t["seq"], "ms": t["ms"]},
                      separators=(",", ":"))


def _studio_current_pair():
    """اسم الزوج الحالي في المرآة بصيغة _web_pair_name (نفس مفاتيح المخازن)."""
    with _web_lock:
        asset = _web_state.get("asset") or ""
        tf = _web_state.get("tf") or "1m"
    if not asset:
        return None, None
    # اسم العرض → كود API عبر اللوحة (نفس _resolve_board_name العكسي)
    row_code = None
    with _web_lock:
        for row in _web_state.get("board", []):
            if str(row.get("name", "")) == asset:
                row_code = str(row.get("code", "") or "")
                break
    if not row_code:
        return None, None
    try:
        pair = _web_pair_name(row_code)
    except Exception:
        return None, None
    return pair, tf


_TF_SEC_BY_LABEL = {label: sec for label, sec in TFS}


def _studio_feed_from_store(pair, tf_sec, full_resync):
    """زوّد مرآة الاستوديو من مخزن الويب عند مطابقة (الزوج، الفريم) الحاليين.
    شموع المخزن بصيغة {time,open,high,low,close} تُحوَّل إلى الصيغة المزدوجة
    {t,o,h,l,c,v} نفسها التي يرسلها candlesJson في m62 (norm1 يفهم الاثنتين،
    لكن نرسل المزدوجة حرفيًا كما يرسلها المحرك)."""
    cur_pair, cur_tf = _studio_current_pair()
    if not cur_pair or cur_pair != pair:
        return
    want_sec = _TF_SEC_BY_LABEL.get(cur_tf, 60)
    if int(tf_sec) != int(want_sec):
        return
    # اقرأ من المخزن المناسب (1m من المخزن الأساسي، غيره من مخزن الفريمات)
    candles = None
    digits = 5
    if int(tf_sec) == 60:
        with _web_candle_lock:
            entry = _web_candle_store.get(pair)
            if entry:
                candles = entry.get("candles")
                digits = entry.get("digits") or 5
    else:
        key = _tf_store_key(pair, tf_sec)
        with _web_candle_lock:
            entry = _web_tf_store.get(key)
            if entry:
                candles = entry.get("candles")
                digits = entry.get("digits") or 5
    if not candles:
        return
    dual = [{"t": c.get("time"), "o": c.get("open"), "h": c.get("high"),
             "l": c.get("low"), "c": c.get("close"), "v": c.get("volume") or 0,
             "time": c.get("time"), "open": c.get("open"), "high": c.get("high"),
             "low": c.get("low"), "close": c.get("close"), "volume": c.get("volume") or 0}
            for c in candles[-2400:]]
    with _web_lock:
        _web_state["dec"] = int(digits) if digits else 5
    _web_engine_set_candles(dual, rolled=False)


def _studio_note_new_candle(api_symbol):
    """شمعة جديدة بدأت في بث العملة الحالية → إشعار لفّ (onCandleRolledNow).
    معه يدفع poller الصفحة setCandlesLive (بلا setData — عقد v3.0.45)."""
    cur_pair, _cur_tf = _studio_current_pair()
    if not cur_pair:
        return
    try:
        if _web_pair_name(api_symbol) != cur_pair:
            return
    except Exception:
        return
    # لفّ الشمعة: حدّث الشموع من المخزن ثم أرسل الإشارة الأحادية
    _studio_feed_from_store(cur_pair, _TF_SEC_BY_LABEL.get(_web_state.get("tf", "1m"), 60), True)
    _web_engine_note_roll()


def _studio_engine_online():
    return bool(CONNECTION_ALIVE and CLIENT is not None)


def _studio_push_qx_state():
    """حالة سرفر الشموع → المرآة (نفس تعريف m62: online أو lost = محرك حي)."""
    if _studio_engine_online():
        _web_engine_set_qx_state("online")
    else:
        with _web_lock:
            prev = _web_state.get("qxState")
        _web_engine_set_qx_state("offline" if prev == "online" else prev or "noserver")


def _studio_push_board():
    """لوحة المنصة (instruments) → مرآة الاستوديو بنفس صيغة setBoard في m62:
    {name, payout, open, flag, flag2, code} — أول 120 عملة مفتوحة ثم المغلقة."""
    try:
        entries = _instruments_snapshot()
    except Exception:
        entries = []
    if not entries:
        return
    board = []
    for e in entries:
        try:
            code = str(e.get("asset", ""))
            name = str(e.get("name", ""))
            if not name or not code:
                continue
            board.append({
                "name": name,
                "payout": e.get("payout") if isinstance(e.get("payout"), (int, float)) else 0,
                "open": True if e.get("open") is None else bool(e.get("open")),
                "flag": _flag_uri(name),
                "flag2": "",
                "code": code,
            })
        except Exception:
            continue
    if board:
        _web_engine_set_board(board)


def _studio_mirror_poller():
    """خيط خلفي كل 2 ثانية: يزامن حالة الاتصال واللوحة مع المرآة
    (نفس إيقاع QML — stateChanged/boardChanged تدفع عند حدوثها)."""
    import threading as _th
    _last = 0.0
    while True:
        try:
            _studio_push_qx_state()
            _studio_push_board()
        except Exception:
            pass
        # مؤقت دمج التيك 40ms — مثل _flush_tick في m62 (نبضات متراكمة = دفعة)
        try:
            _studio_flush_tick()
        except Exception:
            pass
        time.sleep(2.0)


def _start_studio_mirror():
    t = threading.Thread(target=_studio_mirror_poller, daemon=True,
                         name="studio-mirror")
    t.start()
    return t

def _studio_boot_json():
    """بوت الصفحة بنفس صيغة boot_files_json في m62 (23650):
    {files, pyTemplate, badiDir, market:{assets, board, added, tfs, asset, tf, live}}
    — market.tfs هو ما يبني أزرار الفريمات الـ11 وmarket.board لوحة العملات."""
    with _web_lock:
        market = {
            "assets": [str(r.get("name", "")) for r in _web_state.get("board", [])],
            "board": _web_state.get("board", []),
            "added": _web_state.get("added", []),
            "tfs": [k for k, _ in TFS],
            "asset": _web_state.get("asset", ""),
            "tf": _web_state.get("tf", "1m"),
            "live": bool(_web_state.get("live", False)),
        }
    return json.dumps({"files": [], "pyTemplate": "",
                       "badiDir": os.path.join(CFG_DIR, "BadiCharts"),
                       "market": market}, ensure_ascii=False)


def _serve_studio_page():
    """صفحة الاستوديو الحقيقية: STUDIO_HTML + BRIDGE_PRE/POST + SHIM
    (نفس build_embedded_html في m62 — البوت يحمل الفريمات الـ11 واللوحة)."""
    boot_json = _studio_boot_json()
    theme_json = json.dumps({"dark": True, "c": DARK, "lang": "ar"})
    html = build_embedded_html(boot_json, theme_json)
    return Response(html, content_type="text/html; charset=utf-8",
                    headers={"Cache-Control": "no-store, no-cache"})


def _build_web_flask_app():
    web_app = Flask(__name__)

    def _json(result, status=200):
        resp = Response(json.dumps(result, separators=(",", ":")),
                        content_type="application/json", status=status)
        resp.headers["Cache-Control"] = "no-cache"
        resp.headers["Access-Control-Allow-Origin"] = "*"
        return resp

    def _serve_chart_page(asset_code=None):
        """صفحة الشارت: نفس استبدالات m62 (PAIR_NAME_RAW / ASSET_CODE_RAW /
        PAIR_DISPLAY / CSS_HERE)."""
        asset_code = (asset_code or "").strip() or globals()["DEFAULT_ASSET"]
        pair_name = _web_pair_name(asset_code)
        display = pair_name.replace("-OTCq", " (OTC)").replace("-OTC", " (OTC)")
        html = _WEB_CHART_HTML.replace("PAIR_NAME_RAW", pair_name)
        html = html.replace("ASSET_CODE_RAW", asset_code)
        html = html.replace("PAIR_DISPLAY", display)
        html = html.replace("CSS_HERE", _WEB_SHARED_CSS)
        return Response(html, content_type="text/html; charset=utf-8",
                        headers={"Cache-Control": "no-store, no-cache"})

    # ========================================================================
    # بطاقة تسجيل الدخول + صفحة الشارت (نفس عقد m62: /pairs=<name>)
    # ========================================================================
    @web_app.route("/")
    def web_home():
        with _login_lock:
            connected = CONNECTION_ALIVE and CLIENT is not None
        if not connected:
            html = _LOGIN_HTML.replace("CSS_HERE", _WEB_SHARED_CSS)
            return Response(html, content_type="text/html; charset=utf-8",
                            headers={"Cache-Control": "no-store, no-cache"})
        # صفحة الاستوديو الحقيقية (STUDIO_HTML + الجسور) — نفس بناء m62
        try:
            return _serve_studio_page()
        except Exception:
            return _serve_chart_page(flask_request.args.get("asset"))

    @web_app.route("/pairs=<path:pair_name>")
    def web_pair_chart(pair_name):
        pair_name = pair_name.strip()
        asset_code = (flask_request.args.get("asset") or "").strip() or _pair_name_to_api(pair_name)
        return _serve_chart_page(asset_code)

    # ========================================================================
    # الدخول عبر البطاقة (بريد + كلمة مرور + PIN)
    # ========================================================================
    @web_app.route("/api/login", methods=["POST"])
    def api_login():
        data = flask_request.get_json(silent=True) or {}
        email = (data.get("email") or "").strip()
        password = data.get("password") or ""
        if not email or not password:
            return _json({"status": "ERROR", "error": "email and password required"}, 400)
        with _login_lock:
            _login_state.update(started=True, success=False, error="", pin_required=False,
                                started_at=time.time())
        if ASYNC_LOOP is None or ASYNC_LOOP.is_closed():
            return _json({"status": "ERROR", "error": "engine not ready"}, 500)

        def _run_login():
            fut = asyncio.run_coroutine_threadsafe(
                connect_quotex(email, password, force_fresh=False, max_attempts=3), ASYNC_LOOP)
            try:
                ok = fut.result(timeout=300)
            except Exception as e:
                ok = False
                _login_state["error"] = str(e)
            with _login_lock:
                _login_state["success"] = bool(ok)
                _login_state["started"] = False   # انتهت المحاولة (نجاح أو فشل)
                if ok:
                    _login_state["pin_required"] = False
            if ok:
                try:
                    fut2 = asyncio.run_coroutine_threadsafe(_after_login_flow(), ASYNC_LOOP)
                    fut2.result(timeout=180)
                except Exception as e:
                    logmsg(f"[login] after-login flow error: {e}")
        threading.Thread(target=_run_login, daemon=True).start()
        time.sleep(2.5)
        with _login_lock:
            if pending_input["waiting"] and pending_input["kind"] == "pin":
                return _json({"status": "PIN"})
        return _json({"status": "STARTED", "check": "/"})

    @web_app.route("/api/pending-input")
    def api_pending_input():
        with _login_lock:
            started = _login_state["started"]
            success = _login_state["success"]
        if success:
            return _json({"status": "OK", "waiting": False, "logged_in": True})
        if pending_input["waiting"] and pending_input["kind"] == "pin":
            return _json({"status": "OK", "waiting": True, "kind": "pin",
                          "prompt": pending_input["prompt"]})
        if started:
            return _json({"status": "OK", "waiting": False, "connecting": True})
        return _json({"status": "OK", "waiting": False})

    @web_app.route("/api/submit-input", methods=["POST"])
    def api_submit_input():
        data = flask_request.get_json(silent=True) or {}
        kind = (data.get("kind") or "").strip()
        value = (data.get("value") or "").strip()
        if kind not in ("pin", "password", "email") or not value:
            return _json({"status": "ERROR", "error": "kind and value required"}, 400)
        WEB_BRIDGE.submit(kind, value)
        return _json({"status": "OK"})

    @web_app.route("/api/login-status")
    def api_login_status():
        with _login_lock:
            return _json({"status": "OK", "started": _login_state["started"],
                          "success": _login_state["success"],
                          "error": _login_state["error"],
                          "connected": bool(CONNECTION_ALIVE and CLIENT is not None)})

    # ========================================================================
    # قائمة العملات (نفس /api/assets في m62 — مدخلات cache 60 ثانية)
    # ========================================================================
    @web_app.route("/api/assets")
    def web_api_assets():
        force = flask_request.args.get("refresh") == "1"
        now = time.time()
        entries = []
        with _web_assets_lock:
            fresh = bool(_web_assets_cache["entries"]) and (now - _web_assets_cache["fetched_at"] < 60.0)
            if force or not fresh:
                entries = _instruments_snapshot()
                if not entries and ASYNC_LOOP is not None and (now - _web_assets_cache["last_attempt"] > 15.0):
                    _web_assets_cache["last_attempt"] = now
                    try:
                        asyncio.run_coroutine_threadsafe(fetch_instruments_now(8.0), ASYNC_LOOP).result(timeout=12)
                        entries = _instruments_snapshot()
                    except Exception:
                        entries = []
                if entries:
                    _web_assets_cache["entries"] = entries
                    _web_assets_cache["fetched_at"] = now
            else:
                entries = _web_assets_cache["entries"]
        with _web_candle_lock:
            live = {k: (len(v.get("candles", [])), v.get("lastUpdate", 0))
                    for k, v in _web_candle_store.items()}
        assets_out = []
        for e in entries:
            code = (e.get("asset") or "").strip()
            if not code:
                continue
            pair = _web_pair_name(code)
            cnt, lu = live.get(pair, (0, 0))
            assets_out.append({
                "asset": code, "pair": pair,
                "name": e.get("name") or code,
                "payout": e.get("payout"),
                "open": e.get("open"),
                "live": cnt > 0, "candleCount": cnt, "lastUpdate": lu,
            })
        with _on_demand_lock:
            od = {k: {"status": v.get("status"), "candles": v.get("candles", 0)}
                  for k, v in _on_demand_state.items()}
        result = {
            "status": "OK" if assets_out else "WAIT",
            "total": len(assets_out),
            "openCount": sum(1 for a in assets_out if a.get("open")),
            "periodSeconds": PERIOD_SECONDS,
            "candleTarget": INITIAL_CANDLES,
            "assets": assets_out,
            "onDemand": od,
            "default_asset": globals()["DEFAULT_ASSET"],
            "connected": bool(CONNECTION_ALIVE and CLIENT is not None),
        }
        return _json(result)

    # ========================================================================
    # الشموع (نفس عقد m62 حرفيًا: pair= + tf= + limit= + validated/LOADING)
    # ========================================================================
    @web_app.route("/api/candles")
    def web_api_candles():
        pair = flask_request.args.get("pair", "").strip()
        if not pair:
            return _json({"status": "ERROR", "error": "Missing pair", "candles": []}, 400)
        tf_label_req = (flask_request.args.get("tf") or "").strip()
        tf_sec_req = _tf_seconds_from_label(tf_label_req) if tf_label_req else None
        if tf_sec_req is not None and tf_sec_req != 60:
            return _tf_serve_candles(pair, tf_sec_req)
        with _web_candle_lock:
            data = _web_candle_store.get(pair)
            if data is None:
                pair_lower = pair.lower()
                for k, v in _web_candle_store.items():
                    if k.lower() == pair_lower:
                        data = v
                        break
        if data is None:
            return _json({"status": "ERROR", "error": f"No data for {pair}",
                          "candles": []}, 404)
        candles = data.get("candles", [])
        validated = data.get("validated", None)
        if validated is None:
            ok, reason, cleaned = _validate_chart_candles(candles)
            validated, candles = ok, (cleaned if ok else candles)
        if CHART_VALIDATE_ENABLED and not validated:
            return _json({
                "status": "LOADING", "pair": pair, "validated": False,
                "reason": data.get("validateReason") or "validating",
                "candle_count": len(candles), "candles": [],
            })
        chart_candles = [{"t": int(c["time"]), "open": c["open"], "high": c["high"],
                          "low": c["low"], "close": c["close"]} for c in candles]
        return _json({"status": "OK", "pair": pair, "digits": data.get("digits", 5),
                      "validated": True, "candle_count": len(chart_candles),
                      "candles": chart_candles})

    def _tf_serve_candles(pair, tf_sec):
        """v12.0: serve a background timeframe from _web_tf_store.
        Same LOADING/OK contract as the M1 gate (verbatim from m62)."""
        tf_sec = int(tf_sec)
        label = _tf_label(tf_sec)
        try:
            limit = int(flask_request.args.get("limit") or TF_SERVE_MAX)
        except (TypeError, ValueError):
            limit = TF_SERVE_MAX
        limit = max(1, min(limit, TF_SERVE_HARD_MAX))
        with _web_candle_lock:
            data = _web_tf_store.get(_tf_store_key(pair, tf_sec))
            if data is None:
                pair_lower = pair.lower()
                for k, v in _web_tf_store.items():
                    if k.endswith(f"|{tf_sec}") and k.split("|")[0].lower() == pair_lower:
                        data = v
                        break
        if data is None:
            return _json({
                "status": "LOADING", "pair": pair, "timeframe": label,
                "periodSeconds": tf_sec, "days": None, "validated": False,
                "reason": "timeframe not loaded yet (background loader)",
                "candle_count": 0, "candles": [],
            })
        candles = data.get("candles", [])
        if CHART_VALIDATE_ENABLED and not data.get("validated"):
            return _json({
                "status": "LOADING", "pair": pair, "timeframe": label,
                "periodSeconds": tf_sec, "days": data.get("days"),
                "validated": False,
                "reason": data.get("validateReason") or "validating",
                "candle_count": len(candles), "candles": [],
            })
        served = candles[-limit:]
        chart_candles = [{"t": int(c["time"]), "open": c["open"], "high": c["high"],
                          "low": c["low"], "close": c["close"]} for c in served]
        return _json({"status": "OK", "pair": pair, "timeframe": label,
                      "periodSeconds": tf_sec, "digits": data.get("digits", 5),
                      "days": data.get("days"), "validated": True,
                      "candle_count": len(chart_candles),
                      "totalStored": len(candles), "candles": chart_candles})

    @web_app.route("/api/last-tick")
    def web_api_last_tick():
        pair = flask_request.args.get("pair", "").strip()
        if not pair:
            return _json({"status": "ERROR", "error": "Missing pair"}, 400)
        tf_label_req = (flask_request.args.get("tf") or "").strip()
        tf_sec_req = _tf_seconds_from_label(tf_label_req) if tf_label_req else None
        with _web_candle_lock:
            if tf_sec_req is not None and tf_sec_req != 60:
                tick = _web_tf_tick.get(_tf_store_key(pair, tf_sec_req))
                if tick is None:
                    pair_lower = pair.lower()
                    for k, v in _web_tf_tick.items():
                        if k.endswith(f"|{tf_sec_req}") and k.split("|")[0].lower() == pair_lower:
                            tick = v
                            break
            else:
                tick = _web_latest_tick.get(pair)
                if tick is None:
                    pair_lower = pair.lower()
                    for k, v in _web_latest_tick.items():
                        if k.lower() == pair_lower:
                            tick = v
                            break
        if tick is None:
            return _json({"status": "WAIT"})
        result = {"status": "OK", "pair": pair, **tick}
        return _json(result)

    @web_app.route("/api/tf-status")
    def web_api_tf_status():
        """timeframe load status for the chart page switcher (verbatim from m62)."""
        pair = flask_request.args.get("pair", "").strip()
        if not pair:
            return _json({"status": "ERROR", "error": "Missing pair"}, 400)
        with _web_candle_lock:
            m1 = _web_candle_store.get(pair)
            if m1 is None:
                pair_lower = pair.lower()
                for k, v in _web_candle_store.items():
                    if k.lower() == pair_lower:
                        m1 = v
                        break
        m1_validated = bool(m1 and m1.get("validated"))
        api_sym = _pair_name_to_api(pair)
        with _TF_BG_LOCK:
            st = dict(_TF_BG_STATE.get(api_sym, {}) or {})
        tfs = [{
            "label": "1M", "seconds": 60,
            "state": ("ready" if m1_validated else "loading"),
            "candles": len(m1.get("candles", [])) if m1 else 0,
            "validated": m1_validated,
            "days": None,
        }]
        for tf_sec in TF_ACTIVE_SECONDS:
            sub = st.get(str(tf_sec)) or {}
            entry_ok = _web_tf_validated(pair, tf_sec)
            with _web_candle_lock:
                entry = _web_tf_store.get(_tf_store_key(pair, tf_sec))
            n_stored = len(entry.get("candles", [])) if entry else 0
            if entry_ok:
                state = "ready"
            else:
                s = sub.get("status") or ("none" if not st.get("requested") else "queued")
                state = "error" if s == "error" else "loading"
            days = sub.get("days")
            if days is None and entry is not None:
                days = entry.get("days")
            if days is None:
                days = TF_DAYS_DEFAULT.get(tf_sec)
            tfs.append({
                "label": _tf_label(tf_sec), "seconds": tf_sec,
                "state": state,
                "job": sub.get("status") or ("none" if not st.get("requested") else "queued"),
                "candles": n_stored or int(sub.get("candles") or 0),
                "validated": entry_ok,
                "days": days,
            })
        return _json({"status": "OK", "pair": pair, "m1Validated": m1_validated,
                      "timeframes": tfs})

    @web_app.route("/api/tf-load")
    def web_api_tf_load():
        """chart page asks for a timeframe reload with a specific number of DAYS
        (the days dialog on timeframe switch) — same contract as m62."""
        pair = flask_request.args.get("pair", "").strip()
        if not pair:
            return _json({"status": "ERROR", "error": "Missing pair"}, 400)
        tf_label_req = (flask_request.args.get("tf") or "").strip()
        tf_sec = _tf_seconds_from_label(tf_label_req)
        if tf_sec is None or tf_sec not in TF_ACTIVE_SECONDS:
            return _json({"status": "ERROR",
                          "error": "unsupported timeframe (use " +
                                   ", ".join(_tf_label(s) for s in TF_ACTIVE_SECONDS) + ")"}, 400)
        days_raw = (flask_request.args.get("days") or "").strip()
        try:
            days = float(days_raw)
        except (TypeError, ValueError):
            days = TF_DAYS_DEFAULT.get(tf_sec, 1.0)
        days = max(TF_DAYS_MIN, min(days, float(HIST_MAX_DAYS) if tf_sec < 60
                                    else float(TF_DAYS_LIMITS.get(tf_sec, 30.0))))
        sym = _pair_name_to_api(pair)
        if CLIENT is None or CLIENT.api is None:
            return _json({"status": "ERROR", "error": "not connected"}, 503)
        if not _ensure_tf_bg_worker():
            return _json({"status": "ERROR", "error": "background worker unavailable"}, 503)
        with _TF_BG_LOCK:
            st = _TF_BG_STATE.setdefault(sym, {})
            st["requested"] = True
            st.setdefault(str(tf_sec), {}).update({"status": "queued",
                                                   "candles": 0, "days": days})
        try:
            _TF_BG_QUEUE.put_nowait((sym, tf_sec, days))
        except Exception as e:
            _tf_set_state(sym, tf_sec, status="error", error=str(e))
            return _json({"status": "ERROR", "error": str(e)}, 503)
        logmsg(f"[tf-load:{sym}:{_tf_label(tf_sec)}] web request: {days} day(s) of candles")
        return _json({"status": "queued", "pair": pair, "asset": sym,
                      "timeframe": _tf_label(tf_sec), "seconds": tf_sec, "days": days})

    @web_app.route("/api/export")
    def web_api_export():
        """download the FULL candle dataset of a pair+timeframe as JSON file."""
        pair = flask_request.args.get("pair", "").strip()
        if not pair:
            return _json({"status": "ERROR", "error": "Missing pair"}, 400)
        tf_label_req = (flask_request.args.get("tf") or "1M").strip()
        tf_sec = _tf_seconds_from_label(tf_label_req) or 60
        with _web_candle_lock:
            if tf_sec == 60:
                entry = _web_candle_store.get(pair)
                if entry is None:
                    pair_lower = pair.lower()
                    for k, v in _web_candle_store.items():
                        if k.lower() == pair_lower:
                            entry = v
                            break
            else:
                entry = _web_tf_store.get(_tf_store_key(pair, tf_sec))
                if entry is None:
                    pair_lower = pair.lower()
                    for k, v in _web_tf_store.items():
                        if k.endswith(f"|{tf_sec}") and k.split("|")[0].lower() == pair_lower:
                            entry = v
                            break
        candles = (entry or {}).get("candles", [])
        asset_code = _pair_name_to_api(pair)
        label = _tf_label(tf_sec)
        payload = {
            "pair": pair, "asset": asset_code, "timeframe": label,
            "periodSeconds": tf_sec, "count": len(candles),
            "firstTime": int(candles[0]["time"]) if candles else None,
            "lastTime": int(candles[-1]["time"]) if candles else None,
            "exportedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "digits": (entry or {}).get("digits", 5),
            "candles": [
                {"t": int(c["time"]), "open": c["open"], "high": c["high"],
                 "low": c["low"], "close": c["close"], "volume": c.get("volume", 1)}
                for c in candles
            ],
        }
        resp = Response(json.dumps(payload, separators=(",", ":")),
                        content_type="application/json")
        resp.headers["Content-Disposition"] = (
            f'attachment; filename="{asset_code}_{label}.json"')
        resp.headers["Cache-Control"] = "no-cache"
        resp.headers["Access-Control-Allow-Origin"] = "*"
        return resp

    # ========================================================================
    # التحميل عند الطلب (نفس /api/request-asset + /api/asset-status في m62)
    # ========================================================================
    @web_app.route("/api/request-asset")
    def web_api_request_asset():
        pair = flask_request.args.get("pair", "").strip()
        asset = flask_request.args.get("asset", "").strip() or _pair_name_to_api(pair)
        res = _request_on_demand_asset(asset)
        return _json(res)

    @web_app.route("/api/asset-status")
    def web_api_asset_status():
        pair = flask_request.args.get("pair", "").strip()
        asset = flask_request.args.get("asset", "").strip() or _pair_name_to_api(pair)
        with _on_demand_lock:
            st = _on_demand_state.get(asset)
            status = st.get("status") if st else None
            error = st.get("error") if st else None
            n = len(st["asset"].candles) if (st and st.get("asset") is not None) else 0
        with _web_candle_lock:
            has_data = pair in _web_candle_store or asset in _web_candle_store
        if status is None and has_data:
            status = "data"
        chart_ready = _web_pair_validated(pair) if has_data else False
        return _json({"status": status or "unknown", "asset": asset, "candles": n,
                      "error": error, "validated": chart_ready,
                      "chartReady": bool(chart_ready and (n > 0 or has_data))})

    # ========================================================================
    # جسر الاستوديو (المرحلة 11): نقاط الصفحة الحقيقية (STUDIO_HTML)
    # ========================================================================
    @web_app.route("/api/bridge/state")
    def web_bridge_state():
        return Response(_web_mirror_state_json(), content_type="application/json",
                        headers={"Cache-Control": "no-store, no-cache"})

    @web_app.route("/api/bridge/tick")
    def web_bridge_tick():
        """التيك الخفيف (نفس lastTickJson→pushTick في QML): شمعة واحدة مدمجة —
        الصفحة تستطلعها كل 120ms فيتحرك السعر الحي بسلاسة مع كل تيك يصل."""
        return Response(_studio_tick_json(), content_type="application/json",
                        headers={"Cache-Control": "no-store, no-cache"})

    @web_app.route("/api/bridge/<cmd>", methods=["POST"])
    def web_bridge_cmd(cmd):
        arg = (flask_request.get_data(cache=True, as_text=True) or "")[:200000]
        # نفس جدول أوامر QML (m62 27440..27500) — حرفيًا قدر ما يخص النسخة
        try:
            if cmd == "ready":
                with _web_lock:
                    _web_state["boot_sent"] = True
            elif cmd == "asset":
                _web_switch(arg, _web_state.get("tf", "1m"))
            elif cmd == "tf":
                _web_switch(_web_state.get("asset") or "", arg)
            elif cmd == "live":
                _web_engine_set_live(arg == "1")
            elif cmd == "assets":
                try:
                    lst = json.loads(arg)
                    with _web_lock:
                        _web_state["added"] = [str(x) for x in lst][:60]
                except Exception:
                    pass
            elif cmd == "logout":
                try:
                    if CLIENT:
                        asyncio.run_coroutine_threadsafe(CLIENT.close(), ASYNC_LOOP)
                except Exception:
                    pass
            elif cmd == "candles-save":
                # تنزيل شموع العملة/الفريم الحاليين — التحويل الفعلي عبر /api/export
                # (الصفحة توجه المتصفح إلى الرابط مباشرة — نفس مسار m62 الوظيفيًا)
                return _json({"ok": True, "redirect": "/api/export"})
            elif cmd == "page" or cmd == "editor" or cmd == "dark" or cmd == "theme"                     or cmd == "dbg" or cmd == "rescan" or cmd == "files" or cmd == "copyuid"                     or cmd == "indvis" or cmd == "signal" or cmd == "opendir":
                pass    # أوامر الواجهة — الصفحة تديرها محليًا
            else:
                pass    # الأوامر غير المدعومة تُقبل بصمت (نفس سلوك QML الفضفاض)
        except Exception as e:
            logmsg(f"[bridge:{cmd}] {e}")
        return _json({"ok": True})

    @web_app.route("/api/health")
    def web_health():
        with _web_candle_lock:
            pair_count = len(_web_candle_store)
        return _json({"status": "OK", "pairs": pair_count,
                      "connected": bool(CONNECTION_ALIVE and CLIENT is not None),
                      "host": QX_HOST,
                      "uptime": int(time.time() - _web_push_stats["start_time"])})

    # اسم قديم مدعوم للتوافق
    @web_app.route("/api/status")
    def api_status_compat():
        return web_health()

    import logging as _logging
    _logging.getLogger("werkzeug").setLevel(_logging.ERROR)
    return web_app

async def fetch_instruments_now(timeout: float = 12.0):
    if CLIENT is None or CLIENT.api is None:
        return []
    try:
        await CLIENT.api.event_registry.clear_event("instruments_ready")
        CLIENT.api.send_websocket_request('42["instruments/get"]')
    except Exception:
        pass
    data = await CLIENT.api.event_registry.wait_event("instruments_ready", timeout=timeout)
    if isinstance(data, list) and data:
        CLIENT.api.instruments = data
    return list(CLIENT.api.instruments or [])

DEFAULT_ASSET = "USDDZD_otc"

async def _after_login_flow():
    """بعد الاتصال: جدولة حلقات الصيانة (نفس ترتيب m62 — بعد الدخول) ثم جلب
    قائمة العملات ثم تحميل العملة الافتراضية."""
    global DEFAULT_ASSET
    # نفس ترتيب m62: الحلقات تُجدول بعد نجاح الدخول لا قبله
    asyncio.run_coroutine_threadsafe(health_monitor(), ASYNC_LOOP)
    asyncio.run_coroutine_threadsafe(auto_reconnect(), ASYNC_LOOP)
    asyncio.run_coroutine_threadsafe(keepalive_loop(), ASYNC_LOOP)
    asyncio.run_coroutine_threadsafe(stale_message_watchdog(), ASYNC_LOOP)
    try:
        await fetch_instruments_now(15.0)
        entries = _instruments_snapshot()
        logmsg(f"[login] asset list: {len(entries)} assets from {QX_HOST}")
        if entries:
            live = {e["asset"] for e in entries}
            if DEFAULT_ASSET not in live:
                # اختر أول عملة مفتوحة إن لم تكن الافتراضية موجودة
                opened = [e["asset"] for e in entries if e.get("open")]
                if opened:
                    DEFAULT_ASSET = opened[0]
                    logmsg(f"[login] default asset not in list -> using {opened[0]}")
    except Exception as e:
        logmsg(f"[login] instruments fetch error: {e}")
    # ===== مرآة الاستوديو (المرحلة 11): بعد الدخول — اللوحة + العملة الافتراضية =====
    try:
        _studio_push_board()
        # اسم العرض من اللوحة إن وجد وإلا الكود نفسه (نفس _resolve_board_name)
        display = DEFAULT_ASSET
        with _web_lock:
            for row in _web_state.get("board", []):
                if str(row.get("code", "")) == str(DEFAULT_ASSET):
                    display = str(row.get("name", DEFAULT_ASSET))
                    break
        _web_engine_set_market(display, "1m", 5)
        _start_studio_mirror()
        logmsg(f"[studio] mirror started — default {display}")
    except Exception as e:
        logmsg(f"[studio] mirror start error: {e}")
    # تحميل العملة الافتراضية (نفس محرك التحميل عند الطلب)
    try:
        await _load_on_demand_asset(DEFAULT_ASSET)
    except Exception as e:
        logmsg(f"[login] default asset load error: {e}")

def _start_web_server():
    if not HAS_FLASK:
        print("[WebServer] Flask not installed -- no dashboard.  pip install flask")
        return
    web_app = _build_web_flask_app()

    def _run():
        try:
            web_app.run(host=WEB_SERVER_HOST, port=WEB_SERVER_PORT,
                        debug=False, use_reloader=False, threaded=True)
        except OSError as e:
            if "Address already in use" in str(e) or "10048" in str(e):
                logmsg(f"[WebServer] Port {WEB_SERVER_PORT} already in use -- trying 8766")
                try:
                    web_app.run(host=WEB_SERVER_HOST, port=WEB_SERVER_PORT + 1,
                                debug=False, use_reloader=False, threaded=True)
                except Exception as e2:
                    logmsg(f"[WebServer] Failed to start: {e2}")
            else:
                logmsg(f"[WebServer] Failed to start: {e}")
        except Exception as e:
            logmsg(f"[WebServer] Error: {e}")

    t = threading.Thread(target=_run, name="WebDashboard", daemon=True)
    t.start()
    time.sleep(0.6)
    url = f"http://{WEB_SERVER_HOST}:{WEB_SERVER_PORT}/"
    print("\n" + "=" * 60)
    print("  [WebServer] BadiChartsStudio Web running at:")
    print(f"  {url}")
    print("  افتح الرابط في المتصفح — بطاقة تسجيل الدخول تظهر هناك")
    print("=" * 60 + "\n")
    if AUTO_OPEN_BROWSER:
        try:
            import webbrowser as _webbrowser
            _opened = _webbrowser.open(url, new=2)
        except Exception as _e:
            _opened = False
            logmsg(f"[WebServer] Auto-open browser failed: {_e}")
        if _opened:
            print(f"  [WebServer] Browser opened automatically -> {url}")
        else:
            print(f"  [WebServer] No browser available -- open manually: {url}")

# ==============================================================================
# SECTION 21: MAIN
# ==============================================================================
def main():
    print("=" * 60)
    print("  BadiChartsStudio Web — Chart-Only Edition")
    print("  (connection + candles + assets engine from BadiChartsStudio_m62)")
    print("=" * 60)
    # النطاق حسب البلد (بنغلاديش -> market-qx.info ، غيرها -> quotex.com)
    resolve_qx_host()
    print(f"  Country: {_GEO_CACHE.get('country') or 'unknown'} -> Domain: {QX_HOST}")
    # سيرفر الويب (يفتح المتصفح تلقائيًا على بطاقة الدخول)
    _start_web_server()
    # أبقِ العملية حية
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("\nShutting down...")
        try:
            if CLIENT: asyncio.run_coroutine_threadsafe(CLIENT.close(), ASYNC_LOOP).result(timeout=5)
        except Exception:
            pass

if __name__ == "__main__":
    main()
