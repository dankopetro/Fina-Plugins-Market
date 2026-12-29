#!/usr/bin/env python3
"""Colgar el timbre de Tuya.

Prioriza el colgado por NOMBRE DE NODO (UI Automator) delegando en
`monitor_ergen.py --hangup`, que busca `tv_doorbell_close`, `speaker_reject` o
`btn_notification_reject` ("Colgar"). Si el monitor no está disponible, usa la
coordenada histórica como último recurso.
"""
import json
import os
import re
import socket
import subprocess
import sys
import time
from typing import Any, Dict, Optional

_HERE: str = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)
try:
    import waydroid_runtime as _runtime
except Exception:
    _runtime = None  # type: ignore

# Configuración Ergen
UDP_IP: str = "127.0.0.1"
UDP_PORT: int = 5555
DEFAULT_IP: str = "127.0.0.1:5555"

# Coordenadas históricas (solo fallback si no hay UI Automator).
BTN_HANGUP_X: int = 360
BTN_HANGUP_Y: int = 760


def find_waydroid_ip() -> str:
    """Busca el target ADB del runtime (Android físico o Waydroid)."""
    if _runtime is not None:
        try:
            target: str = _runtime.resolve_adb_target()
            if target:
                return target
        except Exception:
            pass
    try:
        status_out: str = subprocess.check_output(["waydroid", "status"], text=True, timeout=5)  # type: ignore
        ip_match = re.search(r"IP(?: address)?:\s+((?:\d+\.){3}\d+)", status_out)
        if ip_match:
            return f"{ip_match.group(1)}:5555"
    except Exception:
        pass
    return DEFAULT_IP


def emit_event(data: Dict[str, Any]) -> None:
    """Notifica eventos al sistema Ergen vía UDP."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.sendto(json.dumps(data).encode(), (UDP_IP, UDP_PORT))
    except Exception:
        pass


def find_monitor() -> Optional[str]:
    """Localiza `monitor_ergen.py` junto a este script o en la copia instalada."""
    here: str = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        os.path.join(here, "monitor_ergen.py"),
        os.path.join(
            os.path.expanduser("~"),
            ".config", "Fina", "plugins", "Doorbells", "Tuya", "M8", "monitor_ergen.py",
        ),
    ]
    for candidate in candidates:
        if os.path.isfile(candidate):
            return candidate
    return None


def legacy_hangup(target: str) -> None:
    """Colgado de respaldo con la coordenada histórica."""
    print("👉 [fallback] Presionando botón de colgar por coordenada...")
    subprocess.run(
        ["adb", "-s", target, "shell", "input", "tap", str(BTN_HANGUP_X), str(BTN_HANGUP_Y)],
        capture_output=True,
        timeout=5,
    )  # type: ignore
    time.sleep(1.0)
    subprocess.run(["adb", "-s", target, "shell", "am", "force-stop", "com.tuya.smart"], capture_output=True, timeout=5)  # type: ignore
    subprocess.run(["adb", "-s", target, "shell", "input", "keyevent", "KEYCODE_HOME"], capture_output=True, timeout=5)  # type: ignore


def main() -> None:
    """Terminación de llamada por nodo de UI + limpieza de Tuya Smart."""
    waydroid_target: str = find_waydroid_ip()
    print(f"📞 Finalizando llamada en {waydroid_target}...")

    # 1. Notificar al sistema
    emit_event({"type": "event", "name": "doorbell-hangup", "module": "doorbell"})

    try:
        subprocess.run(["adb", "connect", waydroid_target], capture_output=True, timeout=5)  # type: ignore
    except Exception:
        pass

    monitor: Optional[str] = find_monitor()
    if monitor:
        try:
            print("🧭 Colgando por nodo 'Colgar' (UI Automator)...")
            subprocess.run([sys.executable, monitor, "--hangup"], timeout=60)  # type: ignore
            print("✅ Llamada finalizada por nodo.")
            return
        except Exception as e:
            print(f"⚠️ No se pudo colgar por nodo: {e}. Usando respaldo.")

    legacy_hangup(waydroid_target)
    print("✅ Llamada finalizada y escritorio optimizado.")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
    except Exception as fatal:
        print(f"✗ Fatal: {fatal}")
        sys.exit(1)
