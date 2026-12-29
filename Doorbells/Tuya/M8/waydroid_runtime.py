#!/usr/bin/env python3
"""Detección liviana del runtime para timbres con app (Tuya M8).

Orden de preferencia:
  1. Dispositivo Android físico conectado por ADB con la app Tuya instalada.
  2. Waydroid ya instalado y corriendo con la app Tuya.
  3. Waydroid instalado pero sin sesión / sin app (estado informativo).
  4. Sin runtime.

Este módulo NO instala, inicia ni reinicia Waydroid al importarse. El arranque
legado de Waydroid sólo se permite en Fina Ergen (o con consentimiento explícito
vía ``FINA_DOORBELL_ALLOW_WAYDROID_AUTOSTART=1`` o ``setup_runtime.py --setup``).
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

WAYDROID_DEFAULT_IP = "192.168.240.112"
TUYA_PACKAGE = "com.tuya.smart"
_CACHE: Dict[str, Any] = {"ts": 0.0, "data": None}
_CACHE_TTL = 3.0


def _run(cmd: List[str], timeout: float = 3.0) -> Optional[subprocess.CompletedProcess]:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except Exception:
        return None


def adb_available() -> bool:
    return shutil.which("adb") is not None


def waydroid_available() -> bool:
    return shutil.which("waydroid") is not None


def waydroid_status(timeout: float = 2.5) -> Dict[str, Any]:
    if not waydroid_available():
        return {"installed": False, "running": False, "ip": "", "raw": ""}
    res = _run(["waydroid", "status"], timeout=timeout)
    out = ""
    if res is not None:
        out = (res.stdout or "") + "\n" + (res.stderr or "")
    running = bool(re.search(r"Session:\s*RUNNING", out, re.IGNORECASE))
    ip_match = re.search(r"IP(?: address)?:\s*((?:\d{1,3}\.){3}\d{1,3})", out)
    ip = ip_match.group(1) if ip_match else ""
    if not ip and running:
        res2 = _run(["ip", "-4", "addr", "show", "waydroid0"], timeout=2.0)
        m2 = re.search(r"inet\s+((?:\d{1,3}\.){3}\d{1,3})", (res2.stdout if res2 else "") or "")
        if m2:
            parts = m2.group(1).split(".")
            if len(parts) == 4:
                ip = ".".join(parts[:3] + ["112"])
    return {
        "installed": True,
        "running": running,
        "ip": ip,
        "raw": out[:300],
    }


def adb_devices(timeout: float = 3.0) -> List[Dict[str, str]]:
    if not adb_available():
        return []
    res = _run(["adb", "devices"], timeout=timeout)
    items: List[Dict[str, str]] = []
    for line in (res.stdout if res else "").splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 2 and parts[1] in ("device", "offline", "unauthorized"):
            items.append({"serial": parts[0], "state": parts[1]})
    return items


def _adb_brand(target: str) -> str:
    res = _run(["adb", "-s", target, "shell", "getprop", "ro.product.brand"], timeout=2.0)
    return (res.stdout if res else "").strip().lower()


def _is_waydroid_serial(serial: str, waydroid_ip: str = "") -> bool:
    s = (serial or "").lower()
    if s.startswith("emulator-") or s.startswith("192.168.240.") or "waydroid" in s:
        return True
    if waydroid_ip and s in (waydroid_ip, f"{waydroid_ip}:5555"):
        return True
    if ":" in s:
        return "waydroid" in _adb_brand(serial)
    return False


def _ensure_adb_connected(target: str, timeout: float = 2.5) -> bool:
    if ":" not in target:
        return True
    res = _run(["adb", "connect", target], timeout=timeout)
    return res is not None


def adb_has_package(target: str, package: str = TUYA_PACKAGE, timeout: float = 2.5) -> bool:
    if not adb_available() or not target:
        return False
    _ensure_adb_connected(target)
    res = _run(["adb", "-s", target, "shell", "pm", "path", package], timeout=timeout)
    return bool(res and "package:" in (res.stdout or ""))


def _detect_runtime_uncached() -> Dict[str, Any]:
    ws = waydroid_status()
    w_ip = ws.get("ip") or WAYDROID_DEFAULT_IP
    devices = adb_devices()

    # 1. ADB físico con app
    if adb_available():
        for dev in devices:
            if dev["state"] != "device":
                continue
            serial = dev["serial"]
            if _is_waydroid_serial(serial, ws.get("ip", "")):
                continue
            if adb_has_package(serial):
                return {
                    "state": "ready",
                    "kind": "adb_device",
                    "runtime": "adb",
                    "adb_target": serial,
                    "ip": "",
                    "app_installed": True,
                    "waydroid_installed": bool(ws.get("installed")),
                    "waydroid_running": bool(ws.get("running")),
                    "detail": f"Android físico por ADB ({serial}) con la app Tuya instalada.",
                }

    # 2/3. Waydroid
    if ws.get("installed"):
        if ws.get("running") and adb_available():
            target = f"{w_ip}:5555"
            _ensure_adb_connected(target)
            if adb_has_package(target):
                return {
                    "state": "ready",
                    "kind": "waydroid",
                    "runtime": "waydroid",
                    "adb_target": target,
                    "ip": w_ip,
                    "app_installed": True,
                    "waydroid_installed": True,
                    "waydroid_running": True,
                    "detail": f"Waydroid activo ({target}) con la app Tuya instalada.",
                }
            # Verificar si Waydroid corre pero no expone ADB todavía.
            if not adb_available():
                return {
                    "state": "needs_app",
                    "kind": "waydroid",
                    "runtime": "waydroid",
                    "adb_target": "",
                    "ip": w_ip,
                    "app_installed": False,
                    "waydroid_installed": True,
                    "waydroid_running": True,
                    "detail": "Waydroid corre, pero falta ADB en el sistema para verificar la app Tuya.",
                }
            return {
                "state": "needs_app",
                "kind": "waydroid",
                "runtime": "waydroid",
                "adb_target": target,
                "ip": w_ip,
                "app_installed": False,
                "waydroid_installed": True,
                "waydroid_running": True,
                "detail": "Waydroid está activo pero no se encontró la app Tuya (com.tuya.smart). Instalala dentro de Waydroid.",
            }
        return {
            "state": "stopped",
            "kind": "waydroid",
            "runtime": "waydroid",
            "adb_target": f"{w_ip}:5555",
            "ip": w_ip,
            "app_installed": None,
            "waydroid_installed": True,
            "waydroid_running": False,
            "detail": "Waydroid está instalado pero la sesión no está iniciada.",
        }

    # 4. Algún Android por ADB pero sin app
    if adb_available():
        for dev in devices:
            if dev["state"] == "device":
                serial = dev["serial"]
                return {
                    "state": "needs_app",
                    "kind": "adb_device",
                    "runtime": "adb",
                    "adb_target": serial,
                    "ip": "",
                    "app_installed": False,
                    "waydroid_installed": False,
                    "waydroid_running": False,
                    "detail": f"Dispositivo ADB ({serial}) detectado sin la app Tuya instalada.",
                }

    return {
        "state": "not_installed",
        "kind": "none",
        "runtime": "none",
        "adb_target": "",
        "ip": "",
        "app_installed": False,
        "waydroid_installed": False,
        "waydroid_running": False,
        "detail": "No se detectó Waydroid ni un Android físico por ADB con la app Tuya.",
    }


def detect_runtime(force: bool = False) -> Dict[str, Any]:
    now = time.time()
    cached = _CACHE.get("data")
    if not force and cached is not None and (now - float(_CACHE.get("ts", 0.0))) < _CACHE_TTL:
        return dict(cached)
    data = _detect_runtime_uncached()
    _CACHE["ts"] = now
    _CACHE["data"] = data
    return dict(data)


def invalidate_cache() -> None:
    _CACHE["ts"] = 0.0
    _CACHE["data"] = None


def is_ergen_flavor() -> bool:
    """True si el proceso padre pertenece a Fina Ergen (legado con autostart)."""
    flavor = os.environ.get("FINA_FLAVOR", "").strip().lower()
    if flavor in ("ergen", "seinen"):
        return flavor == "ergen"

    pid = os.getppid()
    for _ in range(8):
        if pid <= 1:
            break
        cmd = ""
        cwd = ""
        exe = ""
        try:
            raw = Path(f"/proc/{pid}/cmdline").read_bytes()
            cmd = raw.replace(b"\0", b" ").decode("utf-8", errors="ignore").lower()
        except Exception:
            pass
        try:
            cwd = os.readlink(f"/proc/{pid}/cwd").lower()
        except Exception:
            pass
        try:
            exe = os.readlink(f"/proc/{pid}/exe").lower()
        except Exception:
            pass
        hay = " ".join((cmd, cwd, exe))
        if "fina-ergen" in hay or "fina_ergen" in hay:
            return True
        if "fina-seinen" in hay or "fina_seinen" in hay:
            return False
        try:
            stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="ignore").split()
            pid = int(stat[3])
        except Exception:
            break
    return False


def allow_waydroid_autostart() -> bool:
    if os.environ.get("FINA_DOORBELL_ALLOW_WAYDROID_AUTOSTART", "").strip().lower() in ("1", "true", "yes", "on"):
        return True
    if os.environ.get("FINA_DOORBELL_NO_WAYDROID_AUTOSTART", "").strip().lower() in ("1", "true", "yes", "on"):
        return False
    return is_ergen_flavor()


def resolve_adb_target() -> str:
    """Target ADB utilizable ahora (físico, Waydroid o fallback histórico)."""
    rt = detect_runtime(force=True)
    if rt.get("state") == "ready" and rt.get("adb_target"):
        return str(rt["adb_target"])
    if rt.get("kind") == "waydroid" and rt.get("ip"):
        return f"{rt['ip']}:5555"
    return f"{WAYDROID_DEFAULT_IP}:5555"


def find_start_script() -> Optional[Path]:
    here = Path(__file__).resolve().parent
    candidates = [
        here / "scripts" / "start_hidden_system.sh",
        here / "start_hidden_system.sh",
        Path.home() / "Descargas" / "Fina-Ergen" / "scripts" / "start_hidden_system.sh",
        Path("/usr/lib/fina-ergen/_up_/scripts/start_hidden_system.sh"),
        Path("/usr/lib/fina-ergen/scripts/start_hidden_system.sh"),
    ]
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def wait_for_ready(timeout: float = 90.0, interval: float = 3.0) -> Dict[str, Any]:
    deadline = time.time() + timeout
    last = detect_runtime(force=True)
    while time.time() < deadline:
        if last.get("state") == "ready":
            return last
        time.sleep(interval)
        last = detect_runtime(force=True)
    return last
