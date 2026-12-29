#!/usr/bin/env python3
"""Estado y setup opt-in del runtime del timbre Tuya M8.

Uso:
  setup_runtime.py --status   # imprime una línea JSON con el estado (no toca nada)
  setup_runtime.py --setup    # setup idempotente con consentimiento explícito

Nunca instala paquetes del sistema con sudo automáticamente. Si Waydroid ya está
instalado pero detenido, ``--setup`` puede iniciar su sesión usando el script
incluido en el plugin. Si falta la app Tuya o Waydroid, explica qué hacer y sale
con código distinto de cero.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import waydroid_runtime as runtime  # noqa: E402


def _payload(st: Dict[str, Any]) -> Dict[str, Any]:
    state = str(st.get("state") or "unknown")
    return {
        "state": state,
        "kind": st.get("kind") or "none",
        "runtime": st.get("runtime") or "none",
        "detail": st.get("detail") or "",
        "adb_target": st.get("adb_target") or "",
        "app_installed": st.get("app_installed"),
        "waydroid_installed": bool(st.get("waydroid_installed")),
        "waydroid_running": bool(st.get("waydroid_running")),
        "ready": state == "ready",
        "setup_required": state != "ready",
        "setup_script": "setup_runtime.py",
    }


def start_waydroid_session() -> tuple[bool, str]:
    script = runtime.find_start_script()
    if not script:
        return False, "No se encontró scripts/start_hidden_system.sh en el plugin."
    log_dir = Path.home() / ".config" / "Fina" / "Logs"
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / "doorbell_waydroid_setup.log"
        log_fh = open(log_path, "a", encoding="utf-8")
    except Exception:
        log_path = None
        log_fh = subprocess.DEVNULL  # type: ignore
    env = os.environ.copy()
    env.setdefault("DISPLAY", ":0")
    try:
        subprocess.Popen(
            ["bash", str(script)],
            cwd=str(script.parent.parent),
            env=env,
            stdout=log_fh,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    except Exception as exc:
        return False, f"No se pudo lanzar el inicio de Waydroid: {exc}"
    return True, f"Inicio de Waydroid lanzado (log: {log_path or 'descartado'})."


def cmd_status() -> int:
    st = runtime.detect_runtime(force=True)
    print(json.dumps(_payload(st), ensure_ascii=False), flush=True)
    return 0


def cmd_setup() -> int:
    st = runtime.detect_runtime(force=True)
    state = st.get("state")
    if state == "ready":
        print(json.dumps(_payload(st), ensure_ascii=False), flush=True)
        return 0

    kind = st.get("kind")
    if kind in ("waydroid",) and st.get("waydroid_installed"):
        if not st.get("waydroid_running"):
            ok, msg = start_waydroid_session()
            if not ok:
                print(json.dumps({**_payload(st), "action": "start_waydroid", "message": msg}, ensure_ascii=False), flush=True)
                return 3
            print(json.dumps({**_payload(st), "action": "start_waydroid", "message": msg}, ensure_ascii=False), flush=True)
            st = runtime.wait_for_ready(timeout=float(os.environ.get("FINA_DOORBELL_SETUP_TIMEOUT", "90")), interval=3.0)
            if st.get("state") == "ready":
                print(json.dumps(_payload(st), ensure_ascii=False), flush=True)
                return 0
            print(json.dumps({**_payload(st), "action": "start_waydroid", "message": "Waydroid no quedó listo a tiempo. Revisá ~/.config/Fina/Logs/doorbell_waydroid_setup.log."}, ensure_ascii=False), flush=True)
            return 4
        print(
            json.dumps(
                {
                    **_payload(st),
                    "action": "install_app",
                    "message": "Waydroid está activo pero falta la app Tuya (com.tuya.smart). Instalá la app dentro de Waydroid con tu APK/tienda y volvé a ejecutar --setup.",
                },
                ensure_ascii=False,
            ),
            flush=True,
        )
        return 2

    if kind == "adb_device":
        print(
            json.dumps(
                {
                    **_payload(st),
                    "action": "install_app",
                    "message": "El dispositivo Android está conectado por ADB pero falta la app Tuya (com.tuya.smart). Instalala en el teléfono y reintentá.",
                },
                ensure_ascii=False,
            ),
            flush=True,
        )
        return 2

    print(
        json.dumps(
            {
                **_payload(st),
                "action": "install_waydroid",
                "message": "Waydroid no está instalado. Instalalo con el gestor de paquetes de tu distro (requiere sudo), iniciá su sesión y volvé a ejecutar setup_runtime.py --setup. También podés usar un Android físico por ADB con la app Tuya.",
            },
            ensure_ascii=False,
        ),
        flush=True,
    )
    return 3


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Estado/setup del runtime del timbre Tuya M8")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--status", action="store_true", help="Sólo informa el estado (JSON)")
    group.add_argument("--setup", action="store_true", help="Setup idempotente con consentimiento")
    args = parser.parse_args(argv)
    if args.setup:
        return cmd_setup()
    return cmd_status()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
    except Exception as exc:
        print(json.dumps({"state": "error", "detail": str(exc)}, ensure_ascii=False), flush=True)
        sys.exit(1)
