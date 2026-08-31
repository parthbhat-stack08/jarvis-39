"""
JARVIS Phone Control — Unified 3-Mode Controller
=================================================

Supports three transport modes:

1) USB ADB
2) Wireless ADB
3) Same-Wi-Fi companion HTTP/WebSocket API

Default mode is AUTO:
    Wi-Fi companion -> Wireless ADB -> USB ADB

Important:
- This file intentionally does not store or transmit a phone PIN/password.
- `wake` only wakes the display; Android's secure lock screen remains the
  authority for authentication.
- The Wi-Fi companion is expected to be a JARVIS companion app/service on the
  phone. The Python module cannot create Android accessibility/system
  privileges by itself.

Environment variables:
    JARVIS_PHONE_MODE=auto|usb|wireless_adb|wifi
    JARVIS_PHONE_ADDRESS=192.168.1.20:5555
    JARVIS_PHONE_API=http://192.168.1.20:8765
    JARVIS_PHONE_API_TOKEN=<optional shared token>

Public entry point:
    phone_control(action, **kwargs)
"""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

ADB_PATH = os.environ.get("ADB_PATH") or shutil.which("adb") or "adb"

DEFAULT_MODE = os.environ.get("JARVIS_PHONE_MODE", "auto").strip().lower()
DEFAULT_ADB_ADDRESS = os.environ.get("JARVIS_PHONE_ADDRESS", "").strip()
DEFAULT_WIFI_API = os.environ.get("JARVIS_PHONE_API", "").strip()
DEFAULT_WIFI_TOKEN = os.environ.get("JARVIS_PHONE_API_TOKEN", "").strip()

SCREENSHOT_DIR = Path(
    os.environ.get(
        "JARVIS_PHONE_SCREENSHOT_DIR",
        str(Path.home() / "Pictures" / "JARVIS_Phone"),
    )
)
SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)

VALID_MODES = {"auto", "usb", "wireless_adb", "wifi"}

APP_PACKAGES = {
    "chrome": "com.android.chrome",
    "youtube": "com.google.android.youtube",
    "whatsapp": "com.whatsapp",
    "instagram": "com.instagram.android",
    "facebook": "com.facebook.katana",
    "spotify": "com.spotify.music",
    "telegram": "org.telegram.messenger",
    "gmail": "com.google.android.gm",
    "maps": "com.google.android.apps.maps",
    "google maps": "com.google.android.apps.maps",
}


# ---------------------------------------------------------------------------
# General helpers
# ---------------------------------------------------------------------------

def _normalize_mode(mode: str | None) -> str:
    value = str(mode or DEFAULT_MODE or "auto").strip().lower()
    aliases = {
        "wireless": "wireless_adb",
        "adb_wireless": "wireless_adb",
        "wifi_adb": "wireless_adb",
        "http": "wifi",
        "websocket": "wifi",
        "companion": "wifi",
    }
    value = aliases.get(value, value)

    if value not in VALID_MODES:
        raise ValueError(
            f"Invalid phone mode '{value}'. "
            f"Use one of: {', '.join(sorted(VALID_MODES))}."
        )

    return value


def _normalize_address(address: str | None) -> str:
    address = str(address or DEFAULT_ADB_ADDRESS or "").strip()

    if not address:
        raise ValueError(
            "No ADB address configured. Expected PHONE_IP:PORT."
        )

    if not re.fullmatch(
        r"(?:[A-Za-z0-9_.-]+|\[[0-9A-Fa-f:]+\]):\d{1,5}",
        address,
    ):
        raise ValueError("Invalid ADB address. Expected PHONE_IP:PORT.")

    port = int(address.rsplit(":", 1)[1])
    if not 1 <= port <= 65535:
        raise ValueError("ADB port must be between 1 and 65535.")

    return address


def _normalize_api_url(api_url: str | None) -> str:
    url = str(api_url or DEFAULT_WIFI_API or "").strip().rstrip("/")

    if not url:
        raise ValueError(
            "No Wi-Fi companion API configured. "
            "Set JARVIS_PHONE_API, e.g. http://192.168.1.20:8765."
        )

    if not re.match(r"^https?://", url, re.IGNORECASE):
        raise ValueError("Wi-Fi companion API must start with http:// or https://.")

    return url


def _validate_coordinates(value: Any, name: str) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be an integer.")

    if number < 0 or number > 20000:
        raise ValueError(f"{name} is outside the safe coordinate range.")

    return number


def _normalize_action(action: str) -> str:
    return (
        str(action or "")
        .strip()
        .lower()
        .replace("-", "_")
        .replace(" ", "_")
    )


def _escape_input_text(text: str) -> str:
    return str(text).replace("%", "%25").replace(" ", "%s")


def _find_package(app_name: str) -> str | None:
    return APP_PACKAGES.get(str(app_name or "").strip().lower())


# ---------------------------------------------------------------------------
# ADB transport
# ---------------------------------------------------------------------------

def _run_adb(
    args: list[str],
    *,
    timeout: float = 10.0,
) -> tuple[bool, str]:
    try:
        result = subprocess.run(
            [ADB_PATH, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )

        stdout = (result.stdout or "").strip()
        stderr = (result.stderr or "").strip()

        if result.returncode != 0:
            return False, stderr or stdout or (
                f"ADB exited with code {result.returncode}"
            )

        return True, stdout

    except FileNotFoundError:
        return False, (
            "ADB was not found. Install Android Platform Tools and "
            "add adb to PATH, or set ADB_PATH."
        )
    except subprocess.TimeoutExpired:
        return False, "ADB command timed out."
    except Exception as exc:
        return False, f"ADB error: {exc}"


def _adb_args(
    args: list[str],
    *,
    address: str | None = None,
) -> list[str]:
    target = str(address or "").strip()

    # Explicit address = wireless ADB.
    if target:
        return ["-s", _normalize_address(target), *args]

    # No -s means normal ADB device selection, which supports USB fallback.
    return args


def _run_adb_device(
    args: list[str],
    *,
    address: str | None = None,
    timeout: float = 10.0,
) -> tuple[bool, str]:
    return _run_adb(
        _adb_args(args, address=address),
        timeout=timeout,
    )


def _binary_adb(
    args: list[str],
    *,
    address: str | None = None,
    timeout: float = 15.0,
) -> tuple[bool, bytes, str]:
    try:
        result = subprocess.run(
            [ADB_PATH, *_adb_args(args, address=address)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )

        error = result.stderr.decode(
            "utf-8",
            errors="replace",
        ).strip()

        return result.returncode == 0, result.stdout, error

    except FileNotFoundError:
        return False, b"", (
            "ADB was not found. Install Android Platform Tools and "
            "add adb to PATH, or set ADB_PATH."
        )
    except subprocess.TimeoutExpired:
        return False, b"", "ADB command timed out."
    except Exception as exc:
        return False, b"", f"ADB error: {exc}"


# ---------------------------------------------------------------------------
# Wi-Fi companion HTTP transport
# ---------------------------------------------------------------------------

def _wifi_request(
    action: str,
    payload: dict[str, Any] | None = None,
    *,
    api_url: str | None = None,
    timeout: float = 8.0,
) -> tuple[bool, dict[str, Any]]:
    """
    POST:
        {api_url}/command

    Body:
        {"action": "...", ...payload}

    Optional header:
        X-JARVIS-Token

    Expected JSON response:
        {"success": true, ...}
    """
    base = _normalize_api_url(api_url)
    url = f"{base}/command"

    body = {
        "action": _normalize_action(action),
        **(payload or {}),
    }

    data = json.dumps(body).encode("utf-8")

    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "JARVIS-Phone-Control/1.0",
    }

    if DEFAULT_WIFI_TOKEN:
        headers["X-JARVIS-Token"] = DEFAULT_WIFI_TOKEN

    request = urllib.request.Request(
        url,
        data=data,
        headers=headers,
        method="POST",
    )

    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()

        parsed = json.loads(raw.decode("utf-8"))

        if isinstance(parsed, dict):
            return bool(parsed.get("success", True)), parsed

        return True, {
            "success": True,
            "message": "Companion accepted the command.",
            "data": parsed,
        }

    except urllib.error.HTTPError as exc:
        try:
            detail = exc.read().decode("utf-8", errors="replace")
        except Exception:
            detail = str(exc)

        return False, {
            "success": False,
            "message": f"Companion HTTP {exc.code}: {detail}",
        }

    except urllib.error.URLError as exc:
        return False, {
            "success": False,
            "message": f"Wi-Fi companion unreachable: {exc.reason}",
        }

    except TimeoutError:
        return False, {
            "success": False,
            "message": "Wi-Fi companion request timed out.",
        }

    except json.JSONDecodeError:
        return False, {
            "success": False,
            "message": "Wi-Fi companion returned invalid JSON.",
        }

    except Exception as exc:
        return False, {
            "success": False,
            "message": f"Wi-Fi companion error: {exc}",
        }


def wifi_status(
    *,
    api_url: str | None = None,
) -> dict[str, Any]:
    base = _normalize_api_url(api_url)

    try:
        request = urllib.request.Request(
            f"{base}/status",
            headers={
                "Accept": "application/json",
                "User-Agent": "JARVIS-Phone-Control/1.0",
                **(
                    {"X-JARVIS-Token": DEFAULT_WIFI_TOKEN}
                    if DEFAULT_WIFI_TOKEN
                    else {}
                ),
            },
            method="GET",
        )

        with urllib.request.urlopen(request, timeout=5.0) as response:
            raw = response.read()

        parsed = json.loads(raw.decode("utf-8"))

        if isinstance(parsed, dict):
            parsed.setdefault("success", True)
            parsed.setdefault("connected", True)
            return parsed

        return {
            "success": True,
            "connected": True,
            "message": "Wi-Fi companion is reachable.",
        }

    except Exception as exc:
        return {
            "success": False,
            "connected": False,
            "message": f"Wi-Fi companion unavailable: {exc}",
        }


def wifi_connect(
    *,
    api_url: str | None = None,
) -> dict[str, Any]:
    result = wifi_status(api_url=api_url)
    result["action"] = "wifi_connect"
    return result


def wifi_disconnect(
    *,
    api_url: str | None = None,
) -> dict[str, Any]:
    # HTTP itself is stateless; this asks the companion to stop its active
    # control session if it implements that endpoint.
    ok, result = _wifi_request(
        "disconnect",
        {},
        api_url=api_url,
    )
    result.setdefault("success", ok)
    result["action"] = "wifi_disconnect"
    return result


# ---------------------------------------------------------------------------
# ADB connection
# ---------------------------------------------------------------------------

def pair(
    address: str,
    pairing_code: str,
) -> dict[str, Any]:
    address = _normalize_address(address)
    pairing_code = str(pairing_code or "").strip()

    if not re.fullmatch(r"\d{6}", pairing_code):
        return {
            "success": False,
            "action": "pair",
            "message": "Android pairing code must be 6 digits.",
        }

    ok, output = _run_adb(
        ["pair", address, pairing_code],
        timeout=15,
    )

    return {
        "success": ok,
        "action": "pair",
        "address": address,
        "message": output or (
            "Wireless pairing completed."
            if ok
            else "Wireless pairing failed."
        ),
    }


def connect(
    address: str | None = None,
) -> dict[str, Any]:
    address = _normalize_address(address)

    ok, output = _run_adb(
        ["connect", address],
        timeout=15,
    )

    success = ok and (
        "connected to" in output.lower()
        or "already connected" in output.lower()
    )

    return {
        "success": success,
        "action": "connect",
        "address": address,
        "message": output or (
            "Phone connected."
            if success
            else "Wireless connection failed."
        ),
    }


def disconnect(
    address: str | None = None,
) -> dict[str, Any]:
    address = _normalize_address(address)

    ok, output = _run_adb(
        ["disconnect", address],
        timeout=10,
    )

    return {
        "success": ok,
        "action": "disconnect",
        "address": address,
        "message": output or (
            "Phone disconnected."
            if ok
            else "Disconnect failed."
        ),
    }


def adb_status(
    address: str | None = None,
) -> dict[str, Any]:
    ok, output = _run_adb(
        ["devices"],
        timeout=5,
    )

    if not ok:
        return {
            "success": False,
            "connected": False,
            "transport": "adb",
            "message": output,
        }

    target = str(address or "").strip() or None

    if target:
        target = _normalize_address(target)

    devices: list[dict[str, str]] = []

    for line in output.splitlines():
        line = line.strip()

        if not line or line.startswith("List of devices"):
            continue

        parts = line.split()

        if len(parts) >= 2:
            devices.append({
                "serial": parts[0],
                "state": parts[1],
            })

    if target:
        connected = any(
            d["serial"] == target and d["state"] == "device"
            for d in devices
        )
    else:
        connected = any(
            d["state"] == "device"
            for d in devices
        )

    transport = None

    if connected:
        selected = [
            d["serial"]
            for d in devices
            if d["state"] == "device"
            and (not target or d["serial"] == target)
        ]

        if selected:
            transport = (
                "wireless_adb"
                if ":" in selected[0]
                else "usb"
            )

    return {
        "success": True,
        "connected": connected,
        "transport": transport,
        "target": target,
        "devices": devices,
        "message": (
            "ADB phone connected."
            if connected
            else "No ready ADB phone connected."
        ),
    }


# ---------------------------------------------------------------------------
# Fixed phone actions — ADB implementation
# ---------------------------------------------------------------------------

def _adb_action(
    action: str,
    *,
    address: str | None = None,
    args: list[str],
    timeout: float = 10.0,
    message: str,
) -> dict[str, Any]:
    ok, output = _run_adb_device(
        args,
        address=address,
        timeout=timeout,
    )

    return {
        "success": ok,
        "action": action,
        "transport": "wireless_adb" if address else "usb_or_adb",
        "message": message if ok else output,
    }


def wake(address: str | None = None) -> dict[str, Any]:
    return _adb_action(
        "wake",
        address=address,
        args=["shell", "input", "keyevent", "KEYCODE_WAKEUP"],
        message="Phone display woken.",
    )


def lock(address: str | None = None) -> dict[str, Any]:
    return _adb_action(
        "lock",
        address=address,
        args=["shell", "input", "keyevent", "KEYCODE_POWER"],
        message="Power/lock key sent.",
    )


def home(address: str | None = None) -> dict[str, Any]:
    return _adb_action(
        "home",
        address=address,
        args=["shell", "input", "keyevent", "KEYCODE_HOME"],
        message="Home pressed.",
    )


def back(address: str | None = None) -> dict[str, Any]:
    return _adb_action(
        "back",
        address=address,
        args=["shell", "input", "keyevent", "KEYCODE_BACK"],
        message="Back pressed.",
    )


def recent(address: str | None = None) -> dict[str, Any]:
    return _adb_action(
        "recent",
        address=address,
        args=["shell", "input", "keyevent", "KEYCODE_APP_SWITCH"],
        message="Recent apps opened.",
    )


def tap(
    x: Any,
    y: Any,
    address: str | None = None,
) -> dict[str, Any]:
    x = _validate_coordinates(x, "x")
    y = _validate_coordinates(y, "y")

    return _adb_action(
        "tap",
        address=address,
        args=["shell", "input", "tap", str(x), str(y)],
        message=f"Tapped ({x}, {y}).",
    )


def swipe(
    x1: Any,
    y1: Any,
    x2: Any,
    y2: Any,
    duration_ms: Any = 400,
    address: str | None = None,
) -> dict[str, Any]:
    x1 = _validate_coordinates(x1, "x1")
    y1 = _validate_coordinates(y1, "y1")
    x2 = _validate_coordinates(x2, "x2")
    y2 = _validate_coordinates(y2, "y2")

    try:
        duration = int(duration_ms)
    except (TypeError, ValueError):
        duration = 400

    duration = max(50, min(duration, 5000))

    return _adb_action(
        "swipe",
        address=address,
        args=[
            "shell",
            "input",
            "swipe",
            str(x1),
            str(y1),
            str(x2),
            str(y2),
            str(duration),
        ],
        message="Swipe completed.",
    )


def type_text(
    text: str,
    address: str | None = None,
) -> dict[str, Any]:
    text = str(text or "").strip()

    if not text:
        return {
            "success": False,
            "action": "type_text",
            "message": "No text supplied.",
        }

    if len(text) > 2000:
        return {
            "success": False,
            "action": "type_text",
            "message": "Text is too long. Maximum 2000 characters.",
        }

    return _adb_action(
        "type_text",
        address=address,
        args=[
            "shell",
            "input",
            "text",
            _escape_input_text(text),
        ],
        timeout=10,
        message="Text entered.",
    )


def open_app(
    app_name: str | None = None,
    package: str | None = None,
    address: str | None = None,
) -> dict[str, Any]:
    if package:
        package = str(package).strip()

        if not re.fullmatch(
            r"[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)+",
            package,
        ):
            return {
                "success": False,
                "action": "open_app",
                "message": "Invalid Android package name.",
            }

        resolved = package
    else:
        resolved = _find_package(str(app_name or ""))

    if not resolved:
        return {
            "success": False,
            "action": "open_app",
            "message": (
                f"Unknown app '{app_name}'. "
                f"Known apps: {', '.join(sorted(APP_PACKAGES))}"
            ),
        }

    return _adb_action(
        "open_app",
        address=address,
        args=[
            "shell",
            "monkey",
            "-p",
            resolved,
            "1",
        ],
        timeout=10,
        message=f"Opened {app_name or resolved}.",
    )


def volume_up(address: str | None = None) -> dict[str, Any]:
    return _adb_action(
        "volume_up",
        address=address,
        args=["shell", "input", "keyevent", "KEYCODE_VOLUME_UP"],
        message="Volume increased.",
    )


def volume_down(address: str | None = None) -> dict[str, Any]:
    return _adb_action(
        "volume_down",
        address=address,
        args=["shell", "input", "keyevent", "KEYCODE_VOLUME_DOWN"],
        message="Volume decreased.",
    )


def volume_mute(address: str | None = None) -> dict[str, Any]:
    return _adb_action(
        "volume_mute",
        address=address,
        args=["shell", "input", "keyevent", "KEYCODE_VOLUME_MUTE"],
        message="Volume muted.",
    )


def brightness(
    level: Any,
    address: str | None = None,
) -> dict[str, Any]:
    try:
        level_int = int(level)
    except (TypeError, ValueError):
        return {
            "success": False,
            "action": "brightness",
            "message": "Brightness must be from 0 to 255.",
        }

    level_int = max(0, min(level_int, 255))

    return _adb_action(
        "brightness",
        address=address,
        args=[
            "shell",
            "settings",
            "put",
            "system",
            "screen_brightness",
            str(level_int),
        ],
        message=f"Brightness set to {level_int}/255.",
    )


def screenshot(
    filename: str | None = None,
    address: str | None = None,
) -> dict[str, Any]:
    safe_name = (
        Path(str(filename)).name
        if filename
        else f"phone_{time.strftime('%Y%m%d_%H%M%S')}.png"
    )

    if not safe_name.lower().endswith(".png"):
        safe_name += ".png"

    destination = SCREENSHOT_DIR / safe_name

    ok, data, error = _binary_adb(
        ["exec-out", "screencap", "-p"],
        address=address,
        timeout=15,
    )

    if not ok:
        return {
            "success": False,
            "action": "screenshot",
            "transport": "wireless_adb" if address else "usb_or_adb",
            "message": error or "Screenshot failed.",
        }

    try:
        destination.write_bytes(data)
    except OSError as exc:
        return {
            "success": False,
            "action": "screenshot",
            "message": f"Could not save screenshot: {exc}",
        }

    return {
        "success": True,
        "action": "screenshot",
        "transport": "wireless_adb" if address else "usb_or_adb",
        "path": str(destination),
        "size_bytes": len(data),
        "message": f"Phone screenshot saved to {destination}",
    }


# ---------------------------------------------------------------------------
# Wi-Fi action mapping
# ---------------------------------------------------------------------------

def _wifi_action(
    action: str,
    payload: dict[str, Any],
    *,
    api_url: str | None = None,
) -> dict[str, Any]:
    ok, result = _wifi_request(
        action,
        payload,
        api_url=api_url,
    )

    result.setdefault("success", ok)
    result.setdefault("action", action)
    result.setdefault("transport", "wifi")
    return result


# ---------------------------------------------------------------------------
# Status / automatic transport selection
# ---------------------------------------------------------------------------

def _transport_status() -> dict[str, Any]:
    wifi: dict[str, Any] | None = None
    adb: dict[str, Any] | None = None

    # Wi-Fi status is checked only when configured.
    if DEFAULT_WIFI_API:
        wifi = wifi_status(api_url=DEFAULT_WIFI_API)

    adb = adb_status(
        DEFAULT_ADB_ADDRESS
        if DEFAULT_ADB_ADDRESS
        else None
    )

    return {
        "wifi": wifi,
        "adb": adb,
    }


def _available_auto_transport() -> str | None:
    """
    Priority:
        Wi-Fi companion -> Wireless ADB -> USB ADB

    If an explicit wireless ADB address is configured, ADB status checks it.
    Otherwise any connected ADB device can be used as USB fallback.
    """
    if DEFAULT_WIFI_API:
        wifi = wifi_status(api_url=DEFAULT_WIFI_API)
        if wifi.get("connected"):
            return "wifi"

    if DEFAULT_ADB_ADDRESS:
        wireless = adb_status(DEFAULT_ADB_ADDRESS)
        if wireless.get("connected"):
            return "wireless_adb"

    usb = adb_status()
    if usb.get("connected"):
        return "usb"

    return None


# ---------------------------------------------------------------------------
# Unified dispatcher
# ---------------------------------------------------------------------------

def execute(
    action: str,
    *,
    mode: str | None = None,
    address: str | None = None,
    api_url: str | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    action = _normalize_action(action)
    selected_mode = _normalize_mode(mode)

    try:
        # ---------------------------------------------------------------
        # Status / connection management
        # ---------------------------------------------------------------
        if action in {"status", "device_status", "check_status"}:
            if selected_mode == "wifi":
                return wifi_status(api_url=api_url)

            if selected_mode == "wireless_adb":
                return adb_status(address or DEFAULT_ADB_ADDRESS)

            if selected_mode == "usb":
                result = adb_status()
                result["transport"] = "usb"
                return result

            return {
                "success": True,
                "mode": "auto",
                "active_transport": _available_auto_transport(),
                **_transport_status(),
            }

        if action == "pair":
            return pair(
                address or kwargs.get("pair_address") or "",
                kwargs.get("pairing_code")
                or kwargs.get("code")
                or "",
            )

        if action == "connect":
            if selected_mode == "wifi":
                return wifi_connect(api_url=api_url)

            if selected_mode == "usb":
                return {
                    "success": True,
                    "action": "connect",
                    "transport": "usb",
                    "message": (
                        "USB mode uses the normal ADB device connection. "
                        "Connect the phone by USB and enable USB debugging."
                    ),
                }

            return connect(address or DEFAULT_ADB_ADDRESS)

        if action == "disconnect":
            if selected_mode == "wifi":
                return wifi_disconnect(api_url=api_url)

            if selected_mode == "usb":
                return {
                    "success": True,
                    "action": "disconnect",
                    "transport": "usb",
                    "message": "USB device can be physically disconnected.",
                }

            return disconnect(address or DEFAULT_ADB_ADDRESS)

        # ---------------------------------------------------------------
        # Resolve transport
        # ---------------------------------------------------------------
        if selected_mode == "auto":
            selected_mode = _available_auto_transport() or "none"

        if selected_mode == "none":
            return {
                "success": False,
                "action": action,
                "message": (
                    "No phone transport is available. "
                    "Connect the Wi-Fi companion, Wireless ADB, or USB ADB."
                ),
            }

        # ---------------------------------------------------------------
        # Wi-Fi companion
        # ---------------------------------------------------------------
        if selected_mode == "wifi":
            payload = dict(kwargs)

            if action == "open_app":
                payload["app_name"] = (
                    payload.get("app_name")
                    or payload.get("app")
                    or payload.get("name")
                )

            return _wifi_action(
                action,
                payload,
                api_url=api_url,
            )

        # ---------------------------------------------------------------
        # ADB target
        # ---------------------------------------------------------------
        adb_address = None

        if selected_mode == "wireless_adb":
            adb_address = address or DEFAULT_ADB_ADDRESS
            if not adb_address:
                return {
                    "success": False,
                    "action": action,
                    "message": (
                        "Wireless ADB mode requires address='PHONE_IP:PORT' "
                        "or JARVIS_PHONE_ADDRESS."
                    ),
                }

        # USB mode deliberately leaves address empty.
        # ADB then uses the normal USB device.
        if action in {"wake", "wake_screen"}:
            return wake(adb_address)

        if action in {"lock", "lock_screen"}:
            return lock(adb_address)

        if action == "home":
            return home(adb_address)

        if action == "back":
            return back(adb_address)

        if action in {"recent", "recent_apps"}:
            return recent(adb_address)

        if action in {"open_app", "launch_app"}:
            return open_app(
                app_name=(
                    kwargs.get("app_name")
                    or kwargs.get("app")
                    or kwargs.get("name")
                ),
                package=kwargs.get("package"),
                address=adb_address,
            )

        if action == "tap":
            return tap(
                kwargs.get("x"),
                kwargs.get("y"),
                adb_address,
            )

        if action == "swipe":
            return swipe(
                kwargs.get("x1"),
                kwargs.get("y1"),
                kwargs.get("x2"),
                kwargs.get("y2"),
                kwargs.get("duration_ms", 400),
                adb_address,
            )

        if action in {"type_text", "type", "write"}:
            return type_text(
                kwargs.get("text")
                or kwargs.get("value")
                or "",
                adb_address,
            )

        if action in {"volume_up", "increase_volume"}:
            return volume_up(adb_address)

        if action in {"volume_down", "decrease_volume"}:
            return volume_down(adb_address)

        if action in {"volume_mute", "mute"}:
            return volume_mute(adb_address)

        if action in {"brightness", "set_brightness"}:
            return brightness(
                kwargs.get("level")
                if kwargs.get("level") is not None
                else kwargs.get("value"),
                adb_address,
            )

        if action in {"screenshot", "screen_capture"}:
            return screenshot(
                kwargs.get("filename"),
                adb_address,
            )

        return {
            "success": False,
            "action": action,
            "message": f"Unsupported phone action: {action}",
        }

    except ValueError as exc:
        return {
            "success": False,
            "action": action,
            "message": str(exc),
        }

    except Exception as exc:
        return {
            "success": False,
            "action": action,
            "message": f"Phone control failed: {exc}",
        }


def phone_control(
    action: str,
    **kwargs: Any,
) -> dict[str, Any]:
    """JARVIS-facing entry point."""
    return execute(action, **kwargs)


if __name__ == "__main__":
    import json

    print(
        json.dumps(
            execute("status"),
            indent=2,
            ensure_ascii=False,
        )
    )
