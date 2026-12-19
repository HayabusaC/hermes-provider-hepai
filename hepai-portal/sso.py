"""HepAI website SSO.

Captures the site's ``hai_refresh`` cookie from an isolated Chromium session,
then exchanges it at ``POST /api/v1/auths/refresh`` for a JWT: a throwaway Chrome
profile, wait for the cookie via CDP, kill the browser, exchange, and cache the
credentials at ``$HERMES_HOME/hepai-sso.json`` (0600).

The IHEP username/password stay in the browser window — this module never reads
or types credentials.
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import signal
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

WEBSITE_ORIGIN = "https://ai.ihep.ac.cn"
WEBSITE_LOGIN_URL = f"{WEBSITE_ORIGIN}/oauth/ihep/login"
REFRESH_URL = f"{WEBSITE_ORIGIN}/api/v1/auths/refresh"
REFRESH_COOKIE_NAME = "hai_refresh"
TOKEN_REFRESH_WINDOW_S = 900
LOGIN_TIMEOUT_S = 300
_FALLBACK_LIFETIME_S = 300

CHROME_CANDIDATES = (
    "/home/agent/.local/opt/chrome-for-testing/chrome-linux64/chrome",
    "/usr/bin/google-chrome",
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
)


# ── JWT helpers (websiteTokenExpiry / websiteTokenNeedsRefresh) ────────────
def token_expiry(token: str) -> float:
    """Absolute expiry (epoch seconds) from the JWT payload, else now+300s."""
    try:
        encoded = token.split(".")[1]
        padded = encoded.replace("-", "+").replace("_", "/")
        padded += "=" * (-len(padded) % 4)
        payload = json.loads(base64.b64decode(padded))
        exp = payload.get("exp")
        if isinstance(exp, (int, float)) and exp == exp:
            return float(exp)
    except Exception:  # noqa: BLE001 - opaque cookies have no readable expiry
        pass
    return time.time() + _FALLBACK_LIFETIME_S


def token_needs_refresh(token: str, *, now: float | None = None,
                        window: int = TOKEN_REFRESH_WINDOW_S) -> bool:
    try:
        encoded = token.split(".")[1]
        if not encoded:
            return False
        padded = encoded.replace("-", "+").replace("_", "/")
        padded += "=" * (-len(padded) % 4)
        payload = json.loads(base64.b64decode(padded))
        exp = payload.get("exp")
        return isinstance(exp, (int, float)) and exp - (now or time.time()) < window
    except Exception:  # noqa: BLE001
        return False


# ── Refresh-cookie exchange ───────────────────────────────────────────────
def validate_refresh_cookie(value: str) -> str:
    cookie = (value or "").strip()
    if not cookie or any(ch in cookie for ch in " \t\r\n;,"):
        raise ValueError("HepAI website SSO returned an invalid refresh cookie")
    return cookie


def _rotated_refresh_cookie(headers: Any, previous: str) -> str:
    for raw in headers.get_all("Set-Cookie") or []:
        name, _, rest = raw.partition("=")
        if name.strip() == REFRESH_COOKIE_NAME:
            value = rest.split(";", 1)[0].strip()
            try:
                return validate_refresh_cookie(value)
            except ValueError:
                return previous
    return previous


def exchange_refresh_cookie(cookie: str, *, timeout: float = 30.0) -> dict[str, Any]:
    cookie = validate_refresh_cookie(cookie)
    request = urllib.request.Request(
        REFRESH_URL,
        data=b"",
        method="POST",
        headers={
            "Cookie": f"{REFRESH_COOKIE_NAME}={cookie}",
            "X-HAI-Session": "1",
            "Origin": WEBSITE_ORIGIN,
            "Referer": f"{WEBSITE_ORIGIN}/",
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
            raw = response.read().decode("utf-8", "replace")
            headers = response.headers
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"HepAI website SSO refresh failed with HTTP {exc.code}") from exc
    try:
        payload = json.loads(raw)
    except ValueError as exc:
        raise RuntimeError("HepAI website SSO refresh returned invalid JSON") from exc
    token = payload.get("token")
    if not isinstance(token, str) or not token:
        raise RuntimeError("HepAI website SSO refresh returned no token")
    creds = {
        "access": token,
        "refresh": _rotated_refresh_cookie(headers, cookie),
        "expires_at": token_expiry(token),
        "account_id": payload.get("id") if isinstance(payload.get("id"), str) else None,
        "saved_at": time.time(),
    }
    return creds


# ── Credential store ──────────────────────────────────────────────────────
def store_path() -> Path:
    home = os.environ.get("HERMES_HOME") or str(Path.home() / ".hermes")
    return Path(home) / "hepai-sso.json"


def load_credentials() -> dict[str, Any] | None:
    try:
        with open(store_path(), "r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) and data.get("access") and data.get("refresh") else None
    except Exception:  # noqa: BLE001
        return None


def save_credentials(creds: dict[str, Any]) -> None:
    path = store_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(creds, ensure_ascii=False, indent=1), encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(path)


def current_access_token(*, force_refresh: bool = False) -> str | None:
    """Valid website token, refreshed through the stored cookie when stale."""
    creds = load_credentials()
    if not creds:
        return None
    access = str(creds.get("access") or "")
    if not force_refresh and access and not token_needs_refresh(access):
        return access
    try:
        fresh = exchange_refresh_cookie(str(creds["refresh"]))
    except Exception:  # noqa: BLE001 - caller sees None and asks for a login
        return None
    if creds.get("account_id") and not fresh.get("account_id"):
        fresh["account_id"] = creds["account_id"]
    save_credentials(fresh)
    return str(fresh["access"])


# ── Browser capture (captureWebsiteBrowserSession) ────────────────────────
def _chrome_binary() -> str | None:
    override = os.environ.get("HEPAI_SSO_CHROME") or os.environ.get("CHROME_PATH")
    if override and Path(override).exists():
        return override
    for candidate in CHROME_CANDIDATES:
        if Path(candidate).exists():
            return candidate
    return shutil.which("google-chrome") or shutil.which("chromium")


def _display() -> str:
    return os.environ.get("HEPAI_SSO_DISPLAY") or os.environ.get("DISPLAY") or ":2"


def _cdp_cookie(ws_url: str, urls: list[str]) -> list[dict[str, Any]]:
    from websocket import create_connection  # shipped with the Hermes env

    ws = create_connection(ws_url, timeout=10, suppress_origin=True)
    try:
        ws.send(json.dumps({"id": 1, "method": "Network.getCookies", "params": {"urls": urls}}))
        while True:
            message = json.loads(ws.recv())
            if message.get("id") == 1:
                return (message.get("result") or {}).get("cookies") or []
    finally:
        try:
            ws.close()
        except Exception:  # noqa: BLE001
            pass


def capture_refresh_cookie(*, timeout: float = LOGIN_TIMEOUT_S) -> str:
    """Open an isolated Chrome window, wait for ``hai_refresh``, return its value."""
    binary = _chrome_binary()
    if not binary:
        raise RuntimeError("no Chrome/Chromium binary found (set HEPAI_SSO_CHROME)")
    profile = tempfile.mkdtemp(prefix="hermes-hepai-sso-")
    debug_port = int(os.environ.get("HEPAI_SSO_DEBUG_PORT") or 0) or 0
    args = [
        binary,
        f"--user-data-dir={profile}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-blink-features=AutomationControlled",
        "--window-size=1280,900",
        "--password-store=basic",
        WEBSITE_LOGIN_URL,
    ]
    if debug_port:
        args.insert(1, f"--remote-debugging-port={debug_port}")
    else:
        args.insert(1, "--remote-debugging-port=0")
    env = dict(os.environ)
    env["DISPLAY"] = _display()
    process = subprocess.Popen(  # noqa: S603 - fixed binary, fixed flags
        args, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    deadline = time.time() + timeout
    try:
        port_file = Path(profile) / "DevToolsActivePort"
        for _ in range(200):
            if port_file.exists():
                lines = port_file.read_text().splitlines()
                if len(lines) >= 2 and lines[0].strip().isdigit():
                    debug_port = int(lines[0])
                    break
            if process.poll() is not None:
                raise RuntimeError("HepAI sign-in browser exited before the port opened")
            time.sleep(0.1)
        else:
            raise RuntimeError("HepAI sign-in browser did not expose a DevTools port")

        ws_url = None
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{debug_port}/json/list", timeout=2) as resp:
                    targets = json.loads(resp.read().decode())
            except Exception:  # noqa: BLE001 - browser still starting
                targets = []
            pages = [t for t in targets if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]
            if pages:
                ws_url = pages[0]["webSocketDebuggerUrl"]
                break
            if process.poll() is not None:
                raise RuntimeError("HepAI sign-in browser closed before sign-in completed")
            time.sleep(0.25)
        if not ws_url:
            raise RuntimeError("HepAI website login timed out. Start login again.")

        while time.time() < deadline:
            if process.poll() is not None:
                raise RuntimeError("Login window closed before HepAI website sign-in completed")
            try:
                cookies = _cdp_cookie(ws_url, [REFRESH_URL, f"{WEBSITE_ORIGIN}/"])
            except Exception:  # noqa: BLE001 - reconnect while the page navigates
                cookies = []
            for cookie in cookies:
                if cookie.get("name") == REFRESH_COOKIE_NAME and cookie.get("value"):
                    return validate_refresh_cookie(cookie["value"])
            time.sleep(0.25)
        raise RuntimeError("HepAI website login timed out. Start login again.")
    finally:
        try:
            os.killpg(os.getpgid(process.pid), signal.SIGTERM)
            process.wait(timeout=5)
        except Exception:  # noqa: BLE001
            try:
                os.killpg(os.getpgid(process.pid), signal.SIGKILL)
            except Exception:  # noqa: BLE001
                pass
        if not os.environ.get("HEPAI_SSO_KEEP_PROFILE"):
            shutil.rmtree(profile, ignore_errors=True)


def login(*, timeout: float = LOGIN_TIMEOUT_S) -> dict[str, Any]:
    """Full ``/login hepai-website-sso`` equivalent: capture, exchange, persist."""
    cookie = capture_refresh_cookie(timeout=timeout)
    creds = exchange_refresh_cookie(cookie)
    save_credentials(creds)
    return creds
