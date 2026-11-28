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
# SECTION 1: EVENT-DRIVEN WAIT PRIMITIVES (from pyquotex._api._waits)
# ==============================================================================
async def wait_until(predicate: Callable[[], bool], *, timeout: float = 10.0,
                     poll_interval: float = 0.05) -> None:
    async def _loop():
        while not predicate():
            await asyncio.sleep(poll_interval)
    await asyncio.wait_for(_loop(), timeout=timeout)


async def wait_for_first_event(*events: asyncio.Event, timeout: float = 10.0) -> int:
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
        raise asyncio.TimeoutError()
    finally:
        for t in tasks:
            if not t.done():
                t.cancel()


def _schedule_event_set(event: Optional[asyncio.Event], loop: Optional[asyncio.AbstractEventLoop]):
    if event is None:
        return
    try:
        if loop is not None and loop.is_running():
            loop.call_soon_threadsafe(event.set)
        else:
            event.set()
    except RuntimeError:
        pass

# ==============================================================================
# SECTION 2: SESSION PERSISTENCE (session.json — same file & format as m62)
# ==============================================================================
def resource_path(relative_path: str) -> Path:
    global base_dir
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        base_dir = Path(sys._MEIPASS)
    return base_dir / relative_path

def load_session(email: str, user_agent: str = None) -> dict:
    if user_agent is None:
        try:
            user_agent = UserAgent().random if UserAgent else USER_AGENT
        except Exception:
            user_agent = USER_AGENT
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
        self.ws_connected_event: Optional[asyncio.Event] = None
        self.ws_closed_event: Optional[asyncio.Event] = None
        self.auth_accepted_event: Optional[asyncio.Event] = None
        self.auth_rejected_event: Optional[asyncio.Event] = None
        self.ws_error_event: Optional[asyncio.Event] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None

    def init_events(self) -> None:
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
        for ev in (self.ws_connected_event, self.ws_closed_event,
                   self.auth_accepted_event, self.auth_rejected_event,
                   self.ws_error_event):
            if ev is not None:
                ev.clear()

    def signal_ws_connected(self) -> None: _schedule_event_set(self.ws_connected_event, self._loop)
    def signal_ws_closed(self) -> None: _schedule_event_set(self.ws_closed_event, self._loop)
    def signal_auth_accepted(self) -> None: _schedule_event_set(self.auth_accepted_event, self._loop)
    def signal_auth_rejected(self) -> None: _schedule_event_set(self.auth_rejected_event, self._loop)
    def signal_ws_error(self) -> None: _schedule_event_set(self.ws_error_event, self._loop)

def _is_tick_row(row):
    """حارس التيك الحقيقي (v3.0.18): 4 عناصر بالضبط مع وقت وسعر رقميين."""
    return (isinstance(row, list) and len(row) == 4 and isinstance(row[0], str)
            and isinstance(row[1], (int, float)) and isinstance(row[2], (int, float))
            and not isinstance(row[1], bool) and not isinstance(row[2], bool))

def _ws_fire_tick(asset, m):
    """دفع فوري للتيك إلى بناة فريمات الخلفية (نفس دور _ws_fire_tick في m62)."""
    try:
        if m is None or len(m) < 3:
            return
        _tf_stream_tick(str(asset), int(m[1]), float(m[2]))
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
        try:
            if self.api is not None:
                self.api.last_message_at = time.time()
        except Exception:
            pass
        try:
            msg_str = msg.decode("utf-8", errors="ignore") if isinstance(msg, bytes) else str(msg)

            if msg_str == "2":
                try: self.wss.send("3")
                except Exception: pass
                self.state.ssl_Mutual_exclusion = False
                return
            if msg_str == "3":
                self.state.ssl_Mutual_exclusion = False
                return

            # ===== v52: مُجمّع الردود المجزأة =====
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

            # ===== v52: التقاط placeholder الردود الضخمة =====
            if (msg_str and msg_str[0].isdigit() and "51-" in msg_str and "_placeholder" in msg_str):
                self.api._temp_status = msg_str
                self.state.ssl_Mutual_exclusion = False
                return

            if "authorization/reject" in msg_str:
                logger.warning("Token rejected.")
                self.state.check_rejected_connection = True
                self.state.auth_status = AuthStatus.FAILED
                self.state.signal_auth_rejected()
            elif "s_authorization" in msg_str:
                self.state.check_accepted_connection = True
                self.state.check_rejected_connection = False
                self.state.auth_status = AuthStatus.AUTHENTICATED
                self.state.status = WebsocketStatus.CONNECTED
                print("\n" + "=" * 60)
                print("Connected to server successfully")
                print("=" * 60 + "\n")
                self.state.signal_auth_accepted()

            # ===== v52: INSTRUMENTS LIST — الرد المباشر على 42["instruments/get"] =====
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

            # ===== v52: استقبال الحمولة الحقيقية بعد 51-placeholder =====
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
                        self.api.event_registry.set_event(f'candles_ready_{asset}', message), loop)
                    index = message.get("index")
                    if index is not None:
                        asyncio.run_coroutine_threadsafe(
                            self.api.event_registry.set_event(f'candles_ready_{asset}_{index}', message), loop)

            if isinstance(message, dict) and (message.get("liveBalance") or message.get("demoBalance")):
                self.api.account_balance = message

            if isinstance(message, list) and len(message) > 0 and isinstance(message[0], list):
                for row in message:
                    if _is_tick_row(row):
                        self.api.realtime_candles[row[0]] = row
                        self.api.tick_buffers.setdefault(row[0], deque(maxlen=5000)).append(row)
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
        self.state.signal_ws_error()
        try:
            CONNECTION_ALIVE = False
        except Exception:
            pass

    def on_open(self, wss):
        logger.info("Websocket client connected.")
        self.state.check_websocket_if_connect = 1
        self.state.status = WebsocketStatus.CONNECTED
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
        self.tick_buffers = {}
        self.event_registry = EventRegistry()
        self._async_loop: Optional[asyncio.AbstractEventLoop] = None
        self._temp_status = ""
        self.last_message_at: float = time.time()
        self._ws_send_times: list[float] = []
        self._ws_min_interval: float = 0.015
        self._ws_max_per_window: int = 100
        self._ws_window: float = 1.0
        self._throttle_multiplier: float = 1.0
        self._last_send_at: float = 0.0

    @property
    def login(self): return Login(self)

    def _apply_rate_limit(self) -> None:
        now = time.time()
        min_interval = self._ws_min_interval * self._throttle_multiplier
        if self._last_send_at > 0:
            elapsed = now - self._last_send_at
            if elapsed < min_interval:
                time.sleep(min_interval - elapsed)
                now = time.time()
        window_size = self._ws_window * self._throttle_multiplier
        cutoff = now - window_size
        self._ws_send_times = [t for t in self._ws_send_times if t >= cutoff]
        if len(self._ws_send_times) >= self._ws_max_per_window:
            sleep_for = (self._ws_send_times[0] + window_size) - now
            if sleep_for > 0:
                time.sleep(sleep_for)
                now = time.time()
                cutoff = now - window_size
                self._ws_send_times = [t for t in self._ws_send_times if t >= cutoff]
        self._ws_send_times.append(now)
        self._last_send_at = now

    def increase_throttle(self, factor: float = 2.0, max_multiplier: float = 8.0) -> None:
        new_multiplier = min(self._throttle_multiplier * factor, max_multiplier)
        if new_multiplier != self._throttle_multiplier:
            self._throttle_multiplier = new_multiplier
            logger.info(f" Throttle increased to {new_multiplier}x (rate limit stress)")

    def decrease_throttle(self, factor: float = 0.5, min_multiplier: float = 1.0) -> None:
        new_multiplier = max(self._throttle_multiplier * factor, min_multiplier)
        if new_multiplier != self._throttle_multiplier:
            self._throttle_multiplier = new_multiplier
            logger.info(f" Throttle restored to {new_multiplier}x")

    def send_websocket_request(self, data, no_force_send=True):
        if no_force_send:
            deadline = time.time() + 5.0
            while (self.state.ssl_Mutual_exclusion or self.state.ssl_Mutual_exclusion_write):
                if time.time() > deadline:
                    break
                time.sleep(0.001)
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
                pass
        self.state.ssl_Mutual_exclusion_write = True
        try:
            if self.websocket_client and self.websocket_client.wss:
                self.websocket_client.wss.send(data)
        finally:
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
        self.state.init_events()
        self.state.reset_events()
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
        if self.state.auth_accepted_event is None:
            self.state.init_events()
        self.state.auth_accepted_event.clear()
        self.state.auth_rejected_event.clear()

        payload = {"session": self.state.SSID, "isDemo": self.account_type, "tournamentId": 0}
        data = f'42["authorization",{json.dumps(payload)}]'
        self.send_websocket_request(data)

        try:
            idx = await wait_for_first_event(
                self.state.auth_accepted_event,
                self.state.auth_rejected_event,
                timeout=timeout,
            )
        except asyncio.TimeoutError:
            return False
        return idx == 0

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
# SECTION 7: QUOTEX STABLE API WITH FULL HISTORY MIXIN (verbatim)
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

def _parse_raw_candles(raw_candles):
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
                if t > 0 and cl > 0:
                    o = o if o > 0 else cl
                    h = h if h > 0 else max(o, cl)
                    l = l if l > 0 else min(o, cl)
                    parsed.append({'time': t, 'open': o, 'high': h, 'low': l, 'close': cl, 'volume': v})
            elif isinstance(c, (list, tuple)) and len(c) >= 5:
                t = int(c[0]); o = float(c[1]); cl = float(c[2]); h = float(c[3]); l = float(c[4])
                v = int(c[5]) if len(c) >= 6 else 0
                if t > 0 and cl > 0:
                    o = o if o > 0 else cl
                    h = h if h > 0 else max(o, cl)
                    l = l if l > 0 else min(o, cl)
                    parsed.append({'time': t, 'open': o, 'high': h, 'low': l, 'close': cl, 'volume': v})
            elif isinstance(c, (list, tuple)) and len(c) >= 2:
                t = int(c[0]); p = float(c[1])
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
        max_workers = max_workers or 1
        chunk_seconds = period * FETCH_CHUNK_SIZE  # period * 200 = 12000s batch
        all_candles = {}
        current_time = int(time.time())
        target_start_time = current_time - amount_of_seconds
        block_size = amount_of_seconds // max_workers
        semaphore = asyncio.Semaphore(max_workers)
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
                    if not self.api or not getattr(self.api.state, 'check_accepted_connection', False):
                        break
                    index = next(_request_counter)
                    batch_data = await self._fetch_historical_batch(asset, oldest_t, chunk_seconds, period, index, timeout)
                    if not batch_data:
                        oldest_t -= chunk_seconds
                        consecutive_failures_in_worker += 1
                        if consecutive_failures_in_worker >= 3:
                            break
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
                    _send_stop["got"] += len(batch_times)
                    if (not _send_stop["stop"]) and _send_stop["got"] >= int(_expected * FETCH_SEND_PCT):
                        _send_stop["stop"] = True               # 95% — توقف وانشر
                    new_oldest = batch_times[0]
                    if progress_callback: progress_callback(start_t - new_oldest, start_t - end_t, len(worker_candles), f"Worker-{worker_id}")
                    oldest_t = new_oldest if new_oldest < oldest_t else oldest_t - chunk_seconds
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
        candles_data = _parse_raw_candles(candles_list)
        for c in candles_data:
            c['time'] = (int(c['time']) // period) * period
        return merge_candles(candles_data)

    async def close(self):
        if self.api: return await self.api.close()
        return True

print("BadiChartWeb: core engine loaded OK")

# ==============================================================================
# SECTION 8: SETTINGS — TIMEFRAMES / DEPTHS / TZ (verbatim from m62)
# ==============================================================================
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

# الفريمات التي تُحمَّل في الخلفية لكل عملة (نفس TF_ACTIVE_SECONDS من m62)
TF_ACTIVE_SECONDS = (5, 10, 15, 30, 300, 600, 900, 1800, 3600, 14400)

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

PERIOD = 1
PERIOD_SECONDS = 60
IS_SUBSECOND = False
SUBSECOND_SECONDS = 0
SUBSECOND_LABEL = ""
SUBSECOND_MAX_CANDLES = 500
SUBSECOND_HISTORY_CANDLES = 500
SUBSECOND_ASSET_DELAY = 2.0
SUBSECOND_FETCH_MARGIN = 1.3
SUBSECOND_MAX_CHUNKS = 5
SUBSECOND_EARLY_EXIT_CANDLES = 85
SUBSECOND_MAX_ZERO_STREAK = 3
SUBSECOND_HISTORY_SECONDS = 3600
BROWSER_CHUNK_1S = 3000
BROWSER_CHUNK_MIN_CANDLES = 60
HIST_MAX_DAYS = 30.0
TF_5S_HISTORY_DAYS = 1.0
TF_5S_CANDLES = 2000       # عمق فريمات الثواني بطريقتها الخاصة (أمر المالك في m62)
TF_5M_CANDLES = 700        # عمق الفريمات 1m+ (نفس INITIAL_CANDLES)
TF_SERVE_MAX = 5000
TF_SERVE_HARD_MAX = 250000
TF_KEEP_MAX = {5: 40000, 10: 20000, 15: 13000, 30: 7000, 300: 3000, 14400: 3000}
TF_DAYS_MIN = 0.01
TF_DAYS_DEFAULT = {5: 1.0, 10: 1.0, 15: 1.0, 30: 1.0, 300: 3.0}
TF_DAYS_LIMITS = {5: 1.0, 10: 1.0, 15: 1.0, 30: 1.0, 300: 180.0}
TF_ENGINE_HARD_CAP = 250000
INITIAL_CANDLES = 1000
MIN_CANDLES_THRESHOLD = 100
HISTORY_DAYS = 0.75
FETCH_DURATION_SECONDS = int(86400 * HISTORY_DAYS)
FETCH_SEND_PCT = 0.95
STREAM_POLL_INTERVAL = 0.05
KEEPALIVE_PING_INTERVAL = 5
RECONNECT_CHECK_INTERVAL = 1
RECONNECT_BASE_DELAY = 2
RECONNECT_MAX_DELAY = 30
STALE_MESSAGE_TIMEOUT = 20
STALE_WATCHDOG_INTERVAL = 3
ENGINEIO_PING_INTERVAL = 20
FETCH_MAX_WORKERS = 5
FETCH_CHUNK_SIZE = 200
FETCH_BATCH_DELAY = 0.1
FETCH_ASSET_DELAY = 0.1
M1_ASSET_DELAY = 1.0
# ===== v8.4/v8.6: جسر 1s->1m لفريم الدقيقة (نفس m62) =====
M1_USE_1S_BRIDGE = True       # set False to fall back to the old M1 bridge fetch
M1_1S_BRIDGE_TARGET = 750     # v8.6: target 1s candles for the bridge (=> ~12 1m candles)
M1_BRIDGE_TIMEOUT = 30        # seconds, bounded wait for the 1s fetch
M1_PARALLEL_FETCH = True
M1_INTRA_ASSET_DELAY = 0.2    # v11.0: stagger between bridge and historical fetch
M1_BRIDGE_REPLACE_COUNT = 6   # v8.13: only the newest N bridge candles replace historical
# ===== BRIDGE FETCH (سد فجوة الشموع الأخيرة بين التاريخي والبث) =====
BRIDGE_FETCH_ENABLED = True
BRIDGE_FETCH_CANDLES = 15
BRIDGE_FETCH_TIMEOUT = 20
BRIDGE_FETCH_SEMAPHORE_LIMIT = 2
_BRIDGE_FETCH_SEMAPHORE = None
MAX_FETCH_RETRIES = 3
RETRY_BACKOFF_BASE = 2.0
RETRY_BACKOFF_MAX = 30.0
MAX_RECONNECTS_DURING_FETCH = 8
STALE_DATA_TIMEOUT = 180
STALE_RATIO_TRIGGER = 0.8
HEALTH_CHECK_INTERVAL = 20

# ===== TZ offset =====
_SYSTEM_TZ_OFFSET = int(datetime.now(timezone.utc).astimezone().utcoffset().total_seconds())
LOCAL_TZ_OFFSET_SECONDS = None  # None = auto

def _get_tz_offset() -> int:
    if LOCAL_TZ_OFFSET_SECONDS is not None:
        return LOCAL_TZ_OFFSET_SECONDS
    return _SYSTEM_TZ_OFFSET

def _align_time(raw_ts: int, period_seconds: int = None) -> int:
    if period_seconds is None:
        period_seconds = PERIOD_SECONDS
    tz = _get_tz_offset()
    return ((int(raw_ts) + tz) // period_seconds) * period_seconds

def _fill_missing_slots(candles: list, period_seconds: int = None, max_gap: int = 1440) -> list:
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
                out.append({'time': slot, 'open': prev['close'], 'high': prev['close'],
                            'low': prev['close'], 'close': prev['close'], 'volume': 0})
                slot += period_seconds
        out.append(dict(curr))
    return out

def _aggregate_sub_minute(candles: list, target_period: int) -> list:
    if not candles or target_period <= 1:
        return list(candles)
    candles = sorted(candles, key=lambda x: x['time'])
    buckets = OrderedDict()
    for c in candles:
        bucket_time = (c['time'] // target_period) * target_period
        if bucket_time not in buckets:
            buckets[bucket_time] = {'time': bucket_time, 'open': c['open'], 'high': c['high'],
                                    'low': c['low'], 'close': c['close'],
                                    'volume': int(c.get('volume', 0) or 0)}
        else:
            b = buckets[bucket_time]
            b['high'] = max(b['high'], c['high'])
            b['low'] = min(b['low'], c['low'])
            b['close'] = c['close']
            b['volume'] += int(c.get('volume', 0) or 0)
    return list(buckets.values())

# ===== FIX K: اكتشاف البلد تلقائياً =====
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

# ==============================================================================
# SECTION 9: LOGGING (same file convention as m62)
# ==============================================================================
LOG_FILE = Path("qxchart.log")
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

# ==============================================================================
# SECTION 11: ASSET (chart-only edition — same candle behavior, no MT4 writes)
# ==============================================================================
class Asset:
    @staticmethod
    def _derive_symbol(raw_symbol: str) -> str:
        s = raw_symbol.strip()
        if s.upper().endswith("_OTC"):
            base = s[:-4].upper()
            if PERIOD_SECONDS < 60:
                return f"{base}OTC{SUBSECOND_LABEL}"[:12]
            return f"{base}-OTC"
        if PERIOD_SECONDS < 60:
            return f"{s.upper()}{SUBSECOND_LABEL}"[:12]
        return s.upper()[:12]

    def __init__(self, symbol):
        self.api_symbol = symbol
        self.symbol = self._derive_symbol(symbol)
        self.period = PERIOD
        self.price = 0.0
        self.previous_price = 0.0
        self.candles = []
        self.streaming = False
        self.stream_task = None
        self.updates = 0
        self.last_update_time = 0.0
        self._bg_tasks = set()

    def digits(self, price=None):
        p = price or self.price or (self.candles[-1]['close'] if self.candles else 0.0)
        if p <= 0: return 5
        if p >= 500: return 3
        if p >= 50: return 4
        return 5

# ==============================================================================
# SECTION 12: HISTORY FETCH MACHINERY (verbatim from m62)
# ==============================================================================
HIST_DEBUG = False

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
    """نفس طريقة فريم 1 دقيقة حرفيًا للفريمات 1m فما فوق (v3.0.26)."""
    if CLIENT is None or CLIENT.api is None:
        return []
    period = int(period)
    if period < 60 and not allow_sub_minute:
        return []                    # فريمات الثواني بطريقتها الخاصة — هذا المسار ليس لها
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
           f"{len(out)} candles in {time.time()-_t0:.1f}s ({batches} batches, {max_workers} workers)")
    return out

async def fetch_candles_once(asset: Asset, idx=1, total=1):
    api_name = asset.api_symbol
    display_name = asset.symbol
    candles = []
    is_sub_minute = PERIOD_SECONDS < 60
    fetch_period = 1 if is_sub_minute else PERIOD_SECONDS
    if is_sub_minute:
        try:
            target_1s_count = int(INITIAL_CANDLES * PERIOD_SECONDS * 1.5)
            chunk_seconds = 500
            all_candles_1s = []
            current_end = time.time()
            max_chunks = 40
            chunks_done = 0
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
                    if empty_chunks_in_a_row < 2:
                        empty_chunks_in_a_row += 1
                        await asyncio.sleep(0.2)
                        continue
                    break
                if not res_chunk or len(res_chunk) == 0:
                    empty_chunks_in_a_row += 1
                    if empty_chunks_in_a_row >= 3:
                        break
                    chunks_done += 1
                    continue
                if len(res_chunk) < 10 and chunks_done > 0:
                    all_candles_1s.extend(res_chunk)
                    break
                empty_chunks_in_a_row = 0
                all_candles_1s.extend(res_chunk)
                chunks_done += 1
                await asyncio.sleep(0.03)
            seen_ts = set()
            unique_1s = []
            for c in all_candles_1s:
                if isinstance(c, dict):
                    ts = int(float(c.get('time', c.get('timestamp', 0))))
                    if ts not in seen_ts:
                        seen_ts.add(ts)
                        unique_1s.append(c)
            candles = unique_1s
        except Exception as e:
            logmsg(f"[fetch:{display_name}] get_candles(period=1) failed: {e}")
    else:
        if hasattr(CLIENT, 'get_historical_candles'):
            _hist_timeout = max(120, int(HISTORY_DAYS * 60 * 2))
            try:
                res = await asyncio.wait_for(
                    CLIENT.get_historical_candles(
                        api_name,
                        amount_of_seconds=FETCH_DURATION_SECONDS,
                        period=PERIOD_SECONDS,
                        max_workers=FETCH_MAX_WORKERS,
                    ),
                    timeout=_hist_timeout,
                )
                if res and len(res) > 0: candles = res
            except asyncio.TimeoutError:
                logmsg(f"[fetch:{display_name}] get_historical_candles timed out after {_hist_timeout}s")
            except Exception as e:
                logmsg(f"[fetch:{display_name}] get_historical_candles failed: {e}")
    if candles:
        formatted = []
        for c in candles:
            if not isinstance(c, dict): continue
            try:
                ts = int(float(c.get("time", c.get("timestamp", 0))))
                aligned = _align_time(ts, period_seconds=fetch_period)
                o, h, l, cl = float(c.get("open", 0)), float(c.get("high", c.get("max", 0))), float(c.get("low", c.get("min", 0))), float(c.get("close", 0))
                if o > 0 and h > 0 and l > 0 and cl > 0:
                    formatted.append({'time': aligned, 'open': o, 'high': h, 'low': l, 'close': cl,
                                      'volume': int(c.get("volume", c.get("vol", 0)) or 0)})
            except Exception: continue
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

def _merge_live_and_server(live, server, period_secs=None):
    period_secs = period_secs or PERIOD_SECONDS
    cur = _align_time(int(time.time()), period_secs)
    m = {c['time']: dict(c) for c in server}
    _lt = sorted(c['time'] for c in live)
    _last2 = set(_lt[-2:]) if len(_lt) >= 2 else set(_lt)
    for c in live:
        t, s = c['time'], m.get(c['time'])
        if s is None:
            m[t] = dict(c)
        elif t >= cur or t in _last2:
            m[t] = {'time': t, 'open': c['open'],
                    'high': max(s['high'], c['high']),
                    'low':  min(s['low'],  c['low']),
                    'close': c['close'], 'volume': c.get('volume', 0)}
        else:
            s['high'] = max(s['high'], c['high'])
            s['low']  = min(s['low'],  c['low'])
    return [m[k] for k in sorted(m)]

async def fetch_candles_with_retry(asset: Asset, max_retries=3, idx=1, total=1):
    is_sub_minute = PERIOD_SECONDS < 60
    threshold = 20 if is_sub_minute else MIN_CANDLES_THRESHOLD
    max_retries = 1 if is_sub_minute else MAX_FETCH_RETRIES
    last_error = None
    candles = []
    for attempt in range(1, max_retries + 1):
        if not CONNECTION_ALIVE or CLIENT is None or CLIENT.api is None:
            logmsg(f"[fetch_retry:{asset.symbol}] connection dead before attempt {attempt}; waiting for reconnect...")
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
        # ===== BRIDGE FETCH: سد فجوة 4-5 شموع بين التاريخي والبث المباشر =====
        # استدعاء آمن: أي خطأ يُرجع candles كما هي دون كسر العملية.
        if candles and len(candles) > 0:
            try:
                candles = await _bridge_fetch_recent_candles(asset, candles)
            except Exception as bridge_err:
                # الأمان التام: لا تُكسر الجلب التاريخي أبداً
                logmsg(f"[fetch_retry:{asset.symbol}] bridge skipped (non-fatal): {bridge_err}")
        if len(candles) >= threshold:
            # v3.0.17 (fix 1): دمج لا يُرجع الشمعة الحية للخلف
            asset.candles = _merge_live_and_server(list(asset.candles or []), candles, PERIOD_SECONDS)
            if asset.candles: asset.price = asset.candles[-1]['close']
            return len(asset.candles), attempt
        asset.candles = _merge_live_and_server(list(asset.candles or []), candles, PERIOD_SECONDS)
        if asset.candles: asset.price = asset.candles[-1]['close']
        if attempt < max_retries:
            delay = min(RETRY_BACKOFF_BASE * (2 ** (attempt - 1)), RETRY_BACKOFF_MAX)
            logmsg(f"[fetch_retry:{asset.symbol}] attempt {attempt}/{max_retries} got {len(candles)} candles; retry in {delay:.1f}s")
            await asyncio.sleep(delay)
    if last_error:
        logmsg(f"[fetch_retry:{asset.symbol}] all {max_retries} attempts failed. Last error: {last_error}")
    return len(candles or []), max_retries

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

async def fetch_1s_and_aggregate_to_1m(asset: Asset, idx: int = 1, total: int = 1):
    """v8.6: Fetch 1-second candles and aggregate them to 1-minute candles.

    جسر M1 الأدق: كل شمعة 1m تُبنى من 60 شمعة 1s متتالية فلا فجوات فيها.
    Returns: (candles_1m, n_1s)
    """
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
    # تجميع 1s -> 1m (كل 60 شمعة 1s متتالية = شمعة 1m واحدة بلا فجوات)
    candles_1m = _aggregate_sub_minute(candles_1s, 60)
    _fetch_elapsed = time.time() - _fetch_start
    print(f"  {asset.symbol:<25} fetched {len(candles_1s)} 1s candles in "
          f"{_fetch_elapsed:.1f}s -> {len(candles_1m)} 1m bridge")
    logmsg(f"[1s_bridge:{asset.symbol}] {len(candles_1s)} 1s -> {len(candles_1m)} 1m bridge candles")
    return candles_1m, len(candles_1s)

async def _m1_bridge_and_history_parallel(asset: Asset, idx: int = 1, total: int = 1, on_hist=None):
    """v11.0: جسر 1s والجلب التاريخي معًا (نفس ميكانيكية m62 — parallel path)."""
    bridge_task = asyncio.ensure_future(
        fetch_1s_and_aggregate_to_1m(asset, idx=idx, total=total))
    await asyncio.sleep(M1_INTRA_ASSET_DELAY)   # stagger — لا نطلق الطلبات في نفس الميلي ثانية
    hist_count, hist_attempt = 0, 0
    try:
        hist_count, hist_attempt = await fetch_candles_with_retry(asset, idx=idx, total=total)
        if on_hist:
            try: on_hist()
            except Exception: pass
    except Exception as e:
        logmsg(f"[m1_parallel:{asset.symbol}] historical fetch failed: {e}")
    try:
        bridge_candles = await asyncio.wait_for(bridge_task, timeout=M1_BRIDGE_TIMEOUT + 5)
    except (asyncio.TimeoutError, Exception):
        bridge_task.cancel()
        bridge_candles = [], 0
    if isinstance(bridge_candles, tuple):
        candles_1m, n_1s = bridge_candles
    else:
        candles_1m, n_1s = [], 0
    return candles_1m, n_1s, hist_count, hist_attempt

async def _bridge_fetch_recent_candles(asset: Asset, existing_candles: list) -> list:
    """جلب جسري لآخر BRIDGE_FETCH_CANDLES شمعة لسد فجوة 4-5 شموع (نفس m62).

    الأمان: أي فشل يُرجع existing_candles كما هي دون كسر العملية.
    """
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
    global _BRIDGE_FETCH_SEMAPHORE
    if _BRIDGE_FETCH_SEMAPHORE is None:
        try:
            _BRIDGE_FETCH_SEMAPHORE = asyncio.Semaphore(BRIDGE_FETCH_SEMAPHORE_LIMIT)
        except RuntimeError:
            return existing_candles
    try:
        async with _BRIDGE_FETCH_SEMAPHORE:
            is_sub_minute = PERIOD_SECONDS < 60
            bridge_end_time = int(time.time())
            if is_sub_minute:
                bridge_1s_offset = BRIDGE_FETCH_CANDLES * PERIOD_SECONDS * 5
                try:
                    bridge_1s = await asyncio.wait_for(
                        CLIENT.get_candles(asset.api_symbol, bridge_end_time,
                                           bridge_1s_offset, 1),
                        timeout=BRIDGE_FETCH_TIMEOUT,
                    )
                except Exception:
                    return existing_candles
                if not bridge_1s:
                    return existing_candles
                bridge_formatted = []
                for c in bridge_1s:
                    if not isinstance(c, dict):
                        continue
                    try:
                        ts = int(float(c.get("time", c.get("timestamp", 0))))
                        p = float(c.get("close", c.get("price", 0)) or 0)
                        if ts > 0 and p > 0:
                            bridge_formatted.append({'time': _align_time(ts, 1), 'open': p,
                                                     'high': p, 'low': p, 'close': p, 'volume': 0})
                    except Exception:
                        continue
                bridge_agg = _aggregate_sub_minute(bridge_formatted, PERIOD_SECONDS)
                return _merge_live_and_server(bridge_agg[-BRIDGE_FETCH_CANDLES * 2:],
                                              existing_candles, PERIOD_SECONDS)
            else:
                bridge_offset = BRIDGE_FETCH_CANDLES * PERIOD_SECONDS
                try:
                    bridge_candles = await asyncio.wait_for(
                        CLIENT.get_candles(asset.api_symbol, bridge_end_time,
                                           bridge_offset, PERIOD_SECONDS),
                        timeout=BRIDGE_FETCH_TIMEOUT,
                    )
                except Exception:
                    return existing_candles
                if not bridge_candles:
                    return existing_candles
                bridge_formatted = []
                for c in bridge_candles:
                    if not isinstance(c, dict):
                        continue
                    try:
                        ts = int(float(c.get("time", c.get("timestamp", 0))))
                        o = float(c.get("open", 0) or 0); h = float(c.get("high", c.get("max", 0)) or 0)
                        l = float(c.get("low", c.get("min", 0)) or 0); cl = float(c.get("close", 0) or 0)
                        if ts > 0 and cl > 0:
                            o = o if o > 0 else cl
                            h = h if h > 0 else max(o, cl)
                            l = l if l > 0 else min(o, cl)
                            bridge_formatted.append({'time': _align_time(ts, PERIOD_SECONDS),
                                                     'open': o, 'high': h, 'low': l, 'close': cl, 'volume': 0})
                    except Exception:
                        continue
                return _merge_live_and_server(bridge_formatted, existing_candles, PERIOD_SECONDS)
    except Exception as e:
        logmsg(f"[bridge:{asset.symbol}] skipped (non-fatal): {e}")
        return existing_candles

print("BadiChartWeb: history machinery loaded OK")

# ==============================================================================
# SECTION 13: WEB STORE (M1 + multi-timeframe) — same shape as m62
# ==============================================================================
WEB_SERVER_PORT = 8765
WEB_SERVER_HOST = "127.0.0.1"
AUTO_OPEN_BROWSER = True

_web_candle_store = {}
_web_candle_lock = threading.RLock()
_web_push_stats = {"total_pushes": 0, "last_push_time": 0, "start_time": time.time()}
_web_latest_tick = {}
_web_assets_cache = {"entries": [], "fetched_at": 0.0, "last_attempt": 0.0}
_web_assets_lock = threading.RLock()

CHART_VALIDATE_ENABLED = True
CHART_VALIDATE_MIN_CANDLES = 50
CHART_VALIDATE_MAX_BAD_RATIO = 0.02
CHART_VALIDATE_MAX_GAP_RATIO = 0.30
CHART_VALIDATE_GAP_TOLERANCE = 1800

def _web_pair_name(api_symbol):
    """Convert api_symbol (e.g. AUDCAD_otc) -> display pair name (AUDCAD-OTCq)."""
    s = api_symbol.strip()
    if s.lower().endswith("_otc"):
        return s[:-4].upper() + "-OTCq"
    return s.upper()

def _pair_name_to_api(pair_name):
    """Reverse of _web_pair_name: 'USDDZD-OTCq' -> 'USDDZD_otc'."""
    s = (pair_name or "").strip()
    if s.endswith("-OTCq"):
        return s[:-5] + "_otc"
    if s.endswith("-OTC"):
        return s[:-4] + "_otc"
    return s

def _validate_chart_candles(candles, period_seconds=None, min_count=None):
    """Verify candle data is complete and sane BEFORE it goes to the chart."""
    try:
        p = int(period_seconds) if period_seconds else int(PERIOD_SECONDS)
    except Exception:
        p = 60
    if not CHART_VALIDATE_ENABLED:
        return True, "disabled", list(candles or [])
    if not candles:
        return False, "empty", []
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
        h = max(h, o, cl)
        l = min(l, o, cl)
        good.append({"time": t, "open": o, "high": h, "low": l, "close": cl,
                     "volume": c.get("volume", 1)})
    if not good:
        return False, "all candles structurally invalid", []
    if bad / max(len(good) + bad, 1) > CHART_VALIDATE_MAX_BAD_RATIO:
        return False, f"too many malformed candles ({bad})", []
    good.sort(key=lambda x: x["time"])
    seen, dedup = set(), []
    for c in good:
        if c["time"] in seen:
            continue
        seen.add(c["time"])
        dedup.append(c)
    mn = int(min_count) if min_count else CHART_VALIDATE_MIN_CANDLES
    try:
        if len(dedup) > 1 and p > 0:
            _imp = (dedup[-1]["time"] - dedup[0]["time"]) // p + 1
            if _imp < mn:
                mn = max(1, int(_imp * 0.8))
    except Exception:
        pass
    if len(dedup) < mn:
        return False, f"only {len(dedup)} candles (need {mn})", []
    try:
        tz = _get_tz_offset()
    except Exception:
        tz = 0
    aligned = sum(1 for c in dedup if (c["time"] % p == 0) or ((c["time"] + tz) % p == 0))
    if aligned / len(dedup) < 0.98:
        return False, f"timestamps misaligned ({aligned}/{len(dedup)})", []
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
                return False, f"gap ratio too high ({missing}/{expected} missing)", []
    return True, "ok", dedup

def _web_update_asset(asset, full_resync=False):
    """Called after every candle update -- pushes data to web candle store."""
    if not asset.candles:
        return
    pair = _web_pair_name(asset.api_symbol)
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
    if full_resync:
        candles_copy = []
        for c in asset.candles[-3000:]:
            d = dict(c)
            d["time"] = int(c.get("time", 0)) - tz_off
            candles_copy.append(d)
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

# ==============================================================================
# SECTION 14: MULTI-TIMEFRAME BACKGROUND (same machinery as m62)
# ==============================================================================
_TF_BG_STATE = {}
_TF_BG_LOCK = threading.RLock()
_TF_CANDLES = {}
_TF_LAST_PRICE = {}
_TF_CAPS = {}
_TF_BG_QUEUE = None
_TF_BG_WORKER = None
_TF_BG_QUEUE_EVT = threading.Event()
_web_tf_store = {}
_web_tf_tick = {}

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
    """Feed ONE tick into the in-memory builder."""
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
    with _web_candle_lock:
        entry = _web_tf_store.get(_tf_store_key(pair, tf_sec))
        if entry is None:
            pl = pair.lower()
            for k, v in _web_tf_store.items():
                if k.endswith(f"|{int(tf_sec)}") and k.split("|")[0].lower() == pl:
                    entry = v
                    break
    return bool(entry and entry.get("validated"))

def _web_update_tf(api_symbol, tf_sec, full_resync=False, days=None):
    """Push a timeframe builder's candles into the per-tf web store (UTC at boundary)."""
    sym = (api_symbol or "").strip()
    if not sym:
        return
    tf_sec = int(tf_sec)
    pair = _web_pair_name(sym)
    try:
        tz_off = int(_get_tz_offset())
    except Exception:
        tz_off = 0
    now_ms = int(time.time() * 1000)
    key = (sym, tf_sec)
    with _TF_BG_LOCK:
        candles = list(_TF_CANDLES.get(key, []))
        lp = _TF_LAST_PRICE.get(key)
    if not candles:
        return
    digits = 5
    if candles:
        p = candles[-1]["close"]
        digits = 3 if p >= 500 else (4 if p >= 50 else 5)
    with _web_candle_lock:
        _web_tf_tick[_tf_store_key(pair, tf_sec)] = {
            "price": float(lp or candles[-1]["close"]),
            "time": int(candles[-1]["time"]) - tz_off,
            "digits": digits,
            "ts": now_ms,
        }
    if full_resync:
        candles_copy = []
        for c in candles[-TF_SERVE_MAX:]:
            d = dict(c)
            d["time"] = int(c.get("time", 0)) - tz_off
            candles_copy.append(d)
        ok, reason, cleaned = _validate_chart_candles(candles_copy, period_seconds=tf_sec)
        with _web_candle_lock:
            _web_tf_store[_tf_store_key(pair, tf_sec)] = {
                "pair": pair,
                "digits": digits,
                "periodSeconds": tf_sec,
                "candles": cleaned if ok else candles_copy,
                "validated": ok,
                "validateReason": None if ok else reason,
                "days": days,
                "lastUpdate": now_ms,
            }

def _tf_stream_tick(api_symbol, ts, price, new_candle=False):
    """Per-tick hook from realtime_stream: feed builders + push the web store."""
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

async def _load_tf_history(api_symbol, tf_sec, days=None, candles=None):
    """Fetch one timeframe's history in the background and seed its builder.

    نفس عقد m62: `candles` يعطي العمق بالشموع — فريمات الثواني بطريقتها
    الخاصة (2000)، وفريمات 1m+ بالطلب الموحد (700)."""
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
    _par_sub = (candles is None and days is not None and days > 0)
    target = None
    if candles is not None and candles > 0:
        target = candles
        seconds_back = int(target * tf_sec * 1.05)
        days = round(seconds_back / 86400.0, 3)
    elif days is not None and days > 0:
        _days_cap = float(HIST_MAX_DAYS) if tf_sec < 60 else float(TF_DAYS_LIMITS.get(tf_sec, 30.0))
        days = max(TF_DAYS_MIN, min(days, _days_cap))
        seconds_back = int(days * 86400)
        cap = min(int(seconds_back / tf_sec) + 2000, TF_ENGINE_HARD_CAP)
        with _TF_BG_LOCK:
            _TF_CAPS[(sym, tf_sec)] = cap
    elif tf_sec < 60:
        target = TF_5S_CANDLES
        seconds_back = int(target * tf_sec * 1.05)
        days = round(seconds_back / 86400.0, 3)
    else:
        seconds_back = int(TF_5M_CANDLES * tf_sec * 1.1)
        days = round(TF_5M_CANDLES * tf_sec / 86400, 2)
    _tf_set_state(sym, tf_sec, status="loading", seconds_back=seconds_back,
                  error=None, candles=0, days=days)
    logmsg(f"[tf:{sym}:{label}] background history fetch: {seconds_back}s ({days} day(s))")
    raw = []
    # (1) طريقة الشموع الأولى نفسها (get_historical_candles) للفريمات 1m+
    if (_par_sub or tf_sec >= 60) and hasattr(CLIENT, "get_historical_candles"):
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
        try:
            raw = await _parallel_tf_history(sym, tf_sec, seconds_back)
        except Exception as e:
            logmsg(f"[tf:{sym}:{label}] parallel (1m-method) fetch failed: {e}")
            raw = []
    if not raw and tf_sec < 60 and _par_sub:
        try:
            raw = await _parallel_tf_history(sym, tf_sec, seconds_back, timeout=15,
                                             allow_sub_minute=True)
        except Exception as e:
            logmsg(f"[tf:{sym}:{label}] parallel (1m-method) fetch failed: {e}")
            raw = []
    if not raw:
        try:
            raw = await browser_style_history(sym, tf_sec, seconds_back, subscribe=False)
        except Exception as e:
            logmsg(f"[tf:{sym}:{label}] native {label} fetch failed: {e}")
            raw = []
    if not raw and tf_sec < 60:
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
    if target is not None and len(dedup) > target:
        dedup = dedup[-target:]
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
    _web_update_tf(sym, tf_sec, full_resync=True, days=days)
    n = len(merged)
    ok = _web_tf_validated(_web_pair_name(sym), tf_sec)
    _tf_set_state(sym, tf_sec, status=("ready" if ok else "loading"),
                  candles=n, days=days, error=None)
    logmsg(f"[tf:{sym}:{label}] done: {n} candles ({days} day(s)) "
           f"({'ready' if ok else 'verification-pending'})")

def _maybe_start_tf_background(api_symbol):
    """Fire-and-forget trigger: once M1 for this asset is chart-ready, enqueue
    the default background loads for every timeframe never scheduled."""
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
    with _web_candle_lock:
        data = _web_candle_store.get(pair)
        if data is None:
            pl = pair.lower()
            for k, v in _web_candle_store.items():
                if k.lower() == pl:
                    data = v
                    break
    return bool(data and data.get("validated"))

async def _tf_bg_worker_loop():
    """Single background worker: process TF history loads one at a time.
    نفس m62: العناصر (sym, tf_sec) للاعب الافتراضي أو (sym, tf_sec, days) لطلب
    الأيام من صفحة الشارت أو (sym, tf_sec, None, candles) لعمق الشموع الحرفي."""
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
        sym, tf_sec = job[0], int(job[1])
        days = None
        candles = None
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
        try:
            await _load_tf_history(sym, tf_sec, days, candles)
        except Exception as e:
            log_exception(f"tf-bg:{sym}:{_tf_label(tf_sec)}", e)
            _tf_set_state(sym, tf_sec, status="error", error=str(e))
        await asyncio.sleep(0.3)

def _ensure_tf_bg_worker():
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

print("BadiChartWeb: web store + multi-tf loaded OK")

# ==============================================================================
# SECTION 15: LIVE STREAMS (realtime_stream + subsecond_stream — verbatim behavior)
# ==============================================================================
async def realtime_stream(asset: Asset):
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
        # اشتراك 1s (M1_USE_1S_BRIDGE دائمًا في نسخة الويب) — نفس سلوك m62
        if PERIOD_SECONDS == 60:
            stream_period = 1  # 1s ticks, aggregate to 1m locally
        else:
            stream_period = 1 if PERIOD_SECONDS < 60 else PERIOD_SECONDS
        await CLIENT.start_candles_stream(internal, stream_period)
        await asyncio.sleep(0.3)  # reduced from 1.5s to minimize gap with historical fetch
        asset.streaming = True
    except Exception as e:
        logmsg(f"[stream:{internal}] failed to start stream: {e}")
        asset.streaming = False
        return
    consecutive_errors = 0
    while CONNECTION_ALIVE:
        try:
            if CLIENT is None or not getattr(getattr(CLIENT, 'api', None), 'state', None) or getattr(CLIENT.api.state, 'status', None) != 1:
                await asyncio.sleep(0.2)
                continue
            # v3.0.17 (fix 2): قراءة كل طابور التيكات — لا آخر تيك فقط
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
                    aligned_time = _align_time(ts)
                    # v3.0.18: التيك الأقدم من نافذة آخر شمعة يُتجاهل بالكامل
                    if asset.candles and aligned_time < asset.candles[-1]['time']:
                        continue    # tick for a closed window — skip entirely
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
                    if asset.price != price:
                        asset.previous_price = asset.price
                    asset.price = price
                    asset.updates += 1
                    asset.last_update_time = time.time()
                    try:
                        _web_update_asset(asset, full_resync=_is_new_candle)
                    except Exception:
                        pass
                    try:
                        _maybe_start_tf_background(internal)
                        _tf_stream_tick(internal, ts, price, _is_new_candle)
                    except Exception:
                        pass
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
            await asyncio.sleep(0.2)
    asset.streaming = False

async def subsecond_stream(asset: Asset):
    """نفس سلوك m62: اشتراك 1s + جدولة جلب تاريخ الثواني في الخلفية."""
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
        await CLIENT.start_candles_stream(internal, 1)
        await asyncio.sleep(0.3)
        asset.streaming = True
        # جدولة الجلب التاريخي لفريم الثواني (طريقة 5S الخاصة)
        async def _bg_fetch():
            asset._bg_tasks.add("sub_hist")
            try:
                await fetch_subsecond_history(asset, target_candles=SUBSECOND_HISTORY_CANDLES)
            except Exception as e:
                logmsg(f"[subfetch:{asset.symbol}] background failed: {e}")
            finally:
                asset._bg_tasks.discard("sub_hist")
        asyncio.ensure_future(_bg_fetch())
    except Exception as e:
        logmsg(f"[stream:{internal}] failed to start subsecond stream: {e}")
        asset.streaming = False
        return
    # نفس حلقة التيكات في realtime_stream لكن بمحاذاة SUBSECOND_SECONDS
    consecutive_errors = 0
    while CONNECTION_ALIVE:
        try:
            if CLIENT is None or not getattr(getattr(CLIENT, 'api', None), 'state', None) or getattr(CLIENT.api.state, 'status', None) != 1:
                await asyncio.sleep(0.2)
                continue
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
                    aligned_time = _subsecond_align(ts)
                    if asset.candles and aligned_time < asset.candles[-1]['time']:
                        continue
                    _is_new_candle = False
                    if asset.candles:
                        last_candle = asset.candles[-1]
                        if last_candle['time'] == aligned_time:
                            last_candle['high'] = max(last_candle['high'], price)
                            last_candle['low'] = min(last_candle['low'], price)
                            last_candle['close'] = price
                        else:
                            _is_new_candle = True
                            period_secs = SUBSECOND_SECONDS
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
                    if len(asset.candles) > SUBSECOND_MAX_CANDLES:
                        asset.candles = asset.candles[-SUBSECOND_MAX_CANDLES:]
                    if asset.price != price:
                        asset.previous_price = asset.price
                    asset.price = price
                    asset.updates += 1
                    asset.last_update_time = time.time()
                    try:
                        _web_update_asset(asset, full_resync=_is_new_candle)
                    except Exception:
                        pass
            await asyncio.sleep(STREAM_POLL_INTERVAL)
        except asyncio.CancelledError:
            asset.streaming = False
            raise
        except asyncio.TimeoutError: continue
        except Exception:
            consecutive_errors += 1
            if consecutive_errors >= 10:
                asset.streaming = False
                return
            await asyncio.sleep(0.2)
    asset.streaming = False

def _subsecond_align(ts: int) -> int:
    """Align timestamp to subsecond window boundary (with TZ offset)."""
    tz = _get_tz_offset()
    return ((int(ts) + tz) // SUBSECOND_SECONDS) * SUBSECOND_SECONDS

# ==============================================================================
# SECTION 16: KEEPALIVE / WATCHDOG / HEALTH / RECONNECT (verbatim behavior)
# ==============================================================================
async def keepalive_loop():
    tick_count = 0
    last_ping_at = 0.0
    while True:
        await asyncio.sleep(0.5)
        now = time.time()
        if now - last_ping_at < KEEPALIVE_PING_INTERVAL:
            continue
        last_ping_at = now
        if not CONNECTION_ALIVE or CLIENT is None or CLIENT.api is None: continue
        try:
            CLIENT.api.send_websocket_request("2", no_force_send=False)
            CLIENT.api.send_websocket_request('42["tick"]', no_force_send=False)
            if tick_count % 3 == 0:
                CLIENT.api.send_websocket_request('42["instruments/get"]', no_force_send=False)
            tick_count += 1
        except Exception:
            pass

async def stale_message_watchdog():
    global CONNECTION_ALIVE, LAST_CONNECTION_DROP_TIME
    while True:
        await asyncio.sleep(STALE_WATCHDOG_INTERVAL)
        if not CONNECTION_ALIVE or CLIENT is None or CLIENT.api is None:
            continue
        try:
            silent_for = time.time() - CLIENT.api.last_message_at
            if silent_for > STALE_MESSAGE_TIMEOUT:
                logmsg(f"[stale_watchdog] no messages for {silent_for:.1f}s "
                       f"(>{STALE_MESSAGE_TIMEOUT}s); recycling connection.")
                if LAST_CONNECTION_DROP_TIME == 0:
                    LAST_CONNECTION_DROP_TIME = time.time()
                CONNECTION_ALIVE = False
                try:
                    if CLIENT.api.websocket_client and CLIENT.api.websocket_client.wss:
                        CLIENT.api.websocket_client.wss.close()
                except Exception:
                    pass
        except Exception as e:
            logmsg(f"[stale_watchdog] error: {e}")

async def health_monitor():
    global CONNECTION_ALIVE
    while True:
        await asyncio.sleep(HEALTH_CHECK_INTERVAL)
        if not CONNECTION_ALIVE or CLIENT is None:
            continue
        try:
            now = time.time()
            stale_count = sum(1 for a in ALL_STREAMING_ASSETS if a.updates > 0 and (now - a.last_update_time) > STALE_DATA_TIMEOUT)
            if stale_count > len(ALL_STREAMING_ASSETS) * STALE_RATIO_TRIGGER:
                logmsg(f"[health_monitor] marking connection DEAD: stale ratio {stale_count}/{len(ALL_STREAMING_ASSETS)}")
                CONNECTION_ALIVE = False
        except Exception:
            pass

async def auto_reconnect():
    global CLIENT, CONNECTION_ALIVE, RECONNECTING, LAST_CONNECTION_DROP_TIME
    consecutive_failures = 0
    while True:
        await asyncio.sleep(RECONNECT_CHECK_INTERVAL)
        if not CONNECTION_ALIVE and LAST_CONNECTION_DROP_TIME == 0:
            LAST_CONNECTION_DROP_TIME = time.time()
            logmsg(f"[reconnect] connection loss detected; will re-fetch if outage exceeds {LONG_DISCONNECT_THRESHOLD}s")
        if CONNECTION_ALIVE or RECONNECTING:
            consecutive_failures = 0
            continue
        RECONNECTING = True
        try:
            if not (EMAIL and PASSWORD):
                RECONNECTING = False
                continue
            delay = 0 if consecutive_failures == 0 else min(RECONNECT_BASE_DELAY * (2 ** (consecutive_failures - 1)), RECONNECT_MAX_DELAY)
            if delay > 0:
                logmsg(f"[reconnect] connection lost, retrying in {delay:.0f}s...")
                await asyncio.sleep(delay)
            else:
                logmsg("[reconnect] connection lost, reconnecting immediately...")
            success = await connect_quotex(EMAIL, PASSWORD, force_fresh=True, max_attempts=1)
            if success:
                logmsg("[reconnect] reconnect successful, restarting streams...")
                consecutive_failures = 0
                if CLIENT is not None and CLIENT.api is not None:
                    CLIENT.api.last_message_at = time.time()
                drop_duration = 0.0
                if LAST_CONNECTION_DROP_TIME > 0:
                    drop_duration = time.time() - LAST_CONNECTION_DROP_TIME
                LAST_CONNECTION_DROP_TIME = 0
                # إعادة تشغيل البث لكل الأصول
                for a in ALL_STREAMING_ASSETS:
                    if not a.streaming:
                        _fn = subsecond_stream if IS_SUBSECOND else realtime_stream
                        a.stream_task = asyncio.ensure_future(_fn(a))
                if drop_duration > LONG_DISCONNECT_THRESHOLD:
                    logmsg("[reconnect] outage exceeded threshold -> re-fetching all candles")
                    asyncio.ensure_future(refetch_all_candles())
            else:
                consecutive_failures += 1
        finally:
            RECONNECTING = False

async def refetch_all_candles():
    """إعادة جلب شموع كل الأصول بعد انقطاع طويل."""
    for a in list(ALL_STREAMING_ASSETS):
        try:
            if IS_SUBSECOND:
                await fetch_subsecond_history(a, target_candles=SUBSECOND_HISTORY_CANDLES)
            else:
                await fetch_candles_with_retry(a)
            _web_update_asset(a, full_resync=True)
        except Exception as e:
            logmsg(f"[refetch:{a.symbol}] failed: {e}")

# ==============================================================================
# SECTION 17: CONNECT (same flow as connect_quotex in m62)
# ==============================================================================
async def connect_quotex(email, password, force_fresh=False, max_attempts=3):
    global CLIENT, CONNECTION_ALIVE, EMAIL, PASSWORD
    EMAIL, PASSWORD = email, password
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
                try:
                    sp = Path(resource_path("session.json"))
                    if sp.exists(): sp.unlink()
                except Exception:
                    pass
            CLIENT = Quotex(email=email, password=password, host=QX_HOST, lang="en")
            check, reason = await CLIENT.connect()
            if check:
                try:
                    await CLIENT.change_account("PRACTICE")
                    await asyncio.sleep(0.5)
                except Exception: pass
                try: await CLIENT.get_all_assets()
                except Exception: pass
                CONNECTION_ALIVE = True
                return True
            else:
                error_msg = str(reason) if reason else "Unknown error"
                logmsg(f"[connect] attempt {attempt}/{max_attempts} failed: {error_msg}")
        except Exception as e:
            logmsg(f"[connect] attempt {attempt}/{max_attempts} raised: {str(e)[:200]}")
            if attempt < max_attempts: await asyncio.sleep(5 * attempt)
    CONNECTION_ALIVE = False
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
            return {"status": "OK", "state": st.get("status"), "queued": True}
        if st is not None and st.get("asset") is not None:
            # loaded before -> just resync the web store
            a = st.get("asset")
            try:
                asyncio.run_coroutine_threadsafe(_resync_asset(a), ASYNC_LOOP)
                return {"status": "OK", "state": "ready", "queued": False}
            except Exception:
                pass
        if len(_on_demand_state) >= _ON_DEMAND_MAX:
            # drop the oldest finished entry
            for k in list(_on_demand_state.keys()):
                if _on_demand_state[k].get("status") in ("error", "ready"):
                    del _on_demand_state[k]
                    break
        _od_set_state(sym, status="queued", last_requested=time.time(), error=None)
    if not _ensure_on_demand_worker():
        _od_set_state(sym, status="error", error="worker unavailable")
        return {"status": "ERROR", "error": "worker unavailable"}
    asyncio.run_coroutine_threadsafe(_on_demand_enqueue(sym), ASYNC_LOOP)
    return {"status": "OK", "state": "queued", "queued": True}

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
    _od_set_state(sym, asset=asset)
    ALL_STREAMING_ASSETS.append(asset)
    try:
        if IS_SUBSECOND:
            asset.stream_task = asyncio.ensure_future(subsecond_stream(asset))
            deadline = time.time() + float(_subsecond_fetch_timeout()) + 5.0
            while time.time() < deadline:
                bg = getattr(asset, '_bg_tasks', None)
                if bg is not None and len(bg) == 0:
                    break
                if len(getattr(asset, 'candles', [])) >= SUBSECOND_HISTORY_CANDLES:
                    break
                if not CONNECTION_ALIVE:
                    break
                await asyncio.sleep(0.5)
        else:
            # 1) live stream FIRST (same order as the default asset)
            asset.stream_task = asyncio.ensure_future(realtime_stream(asset))
            await asyncio.sleep(0.1)
            # v11.0: For M1 with 1s bridge, run the advanced parallel flow:
            #   a) fetch 1s candles + aggregate to 1m -> bridge candles
            #   b) fetch historical 1m candles (fetch_candles_with_retry)
            #   c) merge: [historical] + [bridge (where ts > last historical ts)]
            _is_m1_bridge = (PERIOD_SECONDS == 60 and M1_USE_1S_BRIDGE)
            bridge_1m_candles, n_1s = [], 0
            if _is_m1_bridge and M1_PARALLEL_FETCH:
                # ===== v11.0: PARALLEL path (default) =====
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
                except Exception as e:
                    logmsg(f"[on-demand:{sym}] parallel load failed -> sequential fallback: {e}")
                    bridge_1m_candles, n_1s = [], 0
            if not (_is_m1_bridge and M1_PARALLEL_FETCH):
                # sequential fallback (نفس m62 عند تعطيل المسار المتوازي)
                if _is_m1_bridge:
                    try:
                        bridge_1m_candles, n_1s = await fetch_1s_and_aggregate_to_1m(asset, idx=1, total=1)
                    except Exception as e:
                        logmsg(f"[on-demand:{sym}] 1s->1m bridge failed (non-fatal): {e}")
                        bridge_1m_candles = []
                _saved_bridge = BRIDGE_FETCH_ENABLED
                if _is_m1_bridge:
                    globals()["BRIDGE_FETCH_ENABLED"] = False
                try:
                    cnt, att = await fetch_candles_with_retry(asset, max_retries=MAX_FETCH_RETRIES, idx=1, total=1)
                finally:
                    if _is_m1_bridge:
                        globals()["BRIDGE_FETCH_ENABLED"] = _saved_bridge
                logmsg(f"[on-demand:{sym}] loaded {cnt} candles (attempt {att})")
            # 4) REPLACE/APPEND merge of the newest bridge candles (main-loop logic)
            if bridge_1m_candles and asset.candles:
                bridge_for_merge = bridge_1m_candles[-M1_BRIDGE_REPLACE_COUNT:]
                bridge_by_time = {c["time"]: c for c in bridge_for_merge}
                merged_list = []
                for c in asset.candles:
                    if c["time"] in bridge_by_time:
                        b = bridge_by_time.pop(c["time"])
                        merged_list.append(b)
                    else:
                        merged_list.append(c)
                # أي شموع جسرية أحدث من آخر شمعة تاريخية تُلحق
                last_hist_t = asset.candles[-1]["time"] if asset.candles else 0
                for t in sorted(bridge_by_time):
                    if t > last_hist_t:
                        merged_list.append(bridge_by_time[t])
                merged_list.sort(key=lambda x: x["time"])
                asset.candles = merged_list
                if asset.candles: asset.price = asset.candles[-1]['close']
        # 3) full web resync -> the chart page picks the data up automatically
        _web_update_asset(asset, full_resync=True)
        _maybe_start_tf_background(sym)
        _od_set_state(sym, status="ready", candles=len(asset.candles or []))
    except Exception as e:
        log_exception(f"on-demand:{sym}", e)
        _od_set_state(sym, status="error", error=str(e))

print("BadiChartWeb: streams + loops loaded OK")

# ==============================================================================
# SECTION 19: WEB UI (login card + chart page) — BADI-CHARTS WebGL v2.38.2
# ==============================================================================
_SHARED_CSS = """
:root{--bg-primary:#0a0e17;--bg-nav:#0d1320;--border:#1e293b;--text:#e5e7eb;
      --text-dim:#94a3b8;--text-muted:#64748b;--green:#22c55e;--red:#ef4444;--blue:#3b82f6;}
*{margin:0;padding:0;box-sizing:border-box;}
body{background:var(--bg-primary);color:var(--text);font-family:'Segoe UI',system-ui,-apple-system,sans-serif;}
button{font-family:inherit;}
input{font-family:inherit;}
"""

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

_CHART_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1.0,maximum-scale=5.0,user-scalable=yes,viewport-fit=cover">
<meta name="theme-color" content="#0a0e17">
<title>PAIR_DISPLAY - Live Chart | BadiChartsStudio Web</title>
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
select{background:#0a0e17;color:var(--text);border:1px solid var(--border);border-radius:8px;
       padding:4px 8px;font-size:12px;font-weight:600;outline:none;max-width:200px;}
.conn-dot{width:8px;height:8px;border-radius:50%;background:var(--green);display:inline-block;}
.conn-dot.off{background:var(--red);}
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
.tf-bar{display:flex;align-items:center;gap:6px;margin-left:auto;flex-wrap:wrap;justify-content:flex-end;}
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
  <span class="nav-brand">BadiChartsStudio Web</span>
  <select id="assetSelect" title="اختر العملة / switch asset"></select>
  <span class="nav-engine" id="engineBadge">BADI WebGL</span>
  <span class="conn-dot" id="connDot" title="حالة الاتصال"></span>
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
    <button class="tf-btn" data-sec="10">10S<span class="tf-dot" id="tfDot10" title="10S"></span></button>
    <button class="tf-btn" data-sec="15">15S<span class="tf-dot" id="tfDot15" title="15S"></span></button>
    <button class="tf-btn" data-sec="30">30S<span class="tf-dot" id="tfDot30" title="30S"></span></button>
    <button class="tf-btn active" data-sec="60">1M<span class="tf-dot" id="tfDot60" title="1M"></span></button>
    <button class="tf-btn" data-sec="120">2M<span class="tf-dot" id="tfDot120" title="2M"></span></button>
    <button class="tf-btn" data-sec="180">3M<span class="tf-dot" id="tfDot180" title="3M"></span></button>
    <button class="tf-btn" data-sec="300">5M<span class="tf-dot" id="tfDot300" title="5M"></span></button>
    <button class="tf-btn" data-sec="600">10M<span class="tf-dot" id="tfDot600" title="10M"></span></button>
    <button class="tf-btn" data-sec="900">15M<span class="tf-dot" id="tfDot900" title="15M"></span></button>
    <button class="tf-btn" data-sec="1800">30M<span class="tf-dot" id="tfDot1800" title="30M"></span></button>
    <button class="tf-btn" data-sec="3600">1H<span class="tf-dot" id="tfDot3600" title="1H"></span></button>
    <button class="tf-btn" data-sec="14400">4H<span class="tf-dot" id="tfDot14400" title="4H"></span></button>
    <button class="tf-btn" data-sec="86400">1D<span class="tf-dot" id="tfDot86400" title="1D"></span></button>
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
                + '<p style="margin-top:8px;">Asset: ' + ASSET_CODE + '</p>';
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
const TF_LIST = [{sec:5,label:"5S"},{sec:10,label:"10S"},{sec:15,label:"15S"},{sec:30,label:"30S"},{sec:60,label:"1M"},{sec:120,label:"2M"},{sec:180,label:"3M"},{sec:300,label:"5M"},{sec:600,label:"10M"},{sec:900,label:"15M"},{sec:1800,label:"30M"},{sec:3600,label:"1H"},{sec:14400,label:"4H"},{sec:86400,label:"1D"}];
let curTFSec = 60, curTFLabel = "1M";
const tfDrawn = {};                                    // sec -> drawn once (keepView)
const TF_FULL_POLL_MS = {5:2000,10:2000,15:2000,30:2000,60:500,120:2000,180:2000,300:2000,600:2000,900:2000,1800:2000,3600:2000,14400:2000,86400:2000};
let lastFullFetch = 0;
// ===== v12.1: days-of-candles dialog state =====
const TF_DAYS_DEFAULT = {5:1,10:1,15:1,30:1,120:3,180:3,300:3,600:3,900:3,1800:3,3600:3,14400:3,86400:3};   // dialog default per tf
const TF_DAYS_MAX = {5:30,10:30,15:30,30:30,120:180,180:180,300:180,600:180,900:180,1800:180,3600:180,14400:180,86400:180}; // seconds frames take the unified 30-day cap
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
// ===== asset switcher (نسخة الويب: قائمة منسدلة بدل لوحة الأزواج) =====
let currentApi = ASSET_CODE;
let assetsLoaded = false;
async function pollAssets(){
  try{
    const r = await fetch("/api/assets?refresh=0", {cache:"no-store"});
    if(!r.ok) return;
    const d = await r.json();
    const sel = document.getElementById("assetSelect");
    if(!sel || !d.assets || !d.assets.length) return;
    const prev = currentApi;
    sel.innerHTML = "";
    d.assets.forEach(a => {
      const o = document.createElement("option");
      o.value = a.asset;
      o.textContent = (a.name || a.asset) + (a.open ? "" : " ✕");
      sel.appendChild(o);
    });
    sel.value = prev;
    if(!assetsLoaded && d.default_asset && d.assets.some(a => a.asset === d.default_asset)){
      sel.value = d.default_asset;
    }
    assetsLoaded = true;
    const cd = document.getElementById("connDot");
    if(cd) cd.className = "conn-dot" + (d.connected ? "" : " off");
  }catch(e){}
}
document.getElementById("assetSelect").addEventListener("change", function(){
  const v = this.value;
  if(!v || v === currentApi) return;
  // نفس صفحة m62 لكن بلا إعادة تحميل: نطلب العملة الجديدة بنفس محرك الطلب
  currentApi = v;
  window.location.href = "/?asset=" + encodeURIComponent(v);
});
pollAssets();
setInterval(pollAssets, 10000);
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

# ==============================================================================
# SECTION 20: FLASK SERVER + API ENDPOINTS
# ==============================================================================
_login_state = {"started": False, "success": False, "error": "", "started_at": 0.0,
                "pin_required": False}
_login_lock = threading.Lock()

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
        html = _CHART_HTML.replace("PAIR_NAME_RAW", pair_name)
        html = html.replace("ASSET_CODE_RAW", asset_code)
        html = html.replace("PAIR_DISPLAY", display)
        html = html.replace("CSS_HERE", _SHARED_CSS)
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
            html = _LOGIN_HTML.replace("CSS_HERE", _SHARED_CSS)
            return Response(html, content_type="text/html; charset=utf-8",
                            headers={"Cache-Control": "no-store, no-cache"})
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
