#!/usr/bin/env python3
"""Pruebas offline del parser de notificaciones del timbre.

Carga `monitor_ergen.py` (el que está junto a este archivo), simula volcados de
`dumpsys notification` y verifica que:

- La primera lectura establece la línea base y NO dispara.
- Solo una notificación nueva con `postTime` fresco dispara.
- Se ignoran notificaciones de servicio (ONGOING/FOREGROUND_SERVICE).
- Se ignoran notificaciones de estado/movimiento/batería.
- Se ignora la sección de archivo de `dumpsys`.
- Un toque viejo o de otra app no dispara.

No requiere Waydroid, ADB ni tocar el timbre.
Uso:  python3 test_doorbell_parser.py
"""

import importlib.util
import sys
import time
from pathlib import Path
from typing import Any, Dict, List


def _load_monitor() -> Any:
    """Carga monitor_ergen.py desde el mismo directorio que este test."""
    monitor_path: Path = Path(__file__).resolve().parent / "monitor_ergen.py"
    if not monitor_path.exists():
        raise FileNotFoundError(f"No se encontró el monitor en {monitor_path}")
    spec = importlib.util.spec_from_file_location("monitor_ergen_under_test", monitor_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"No se pudo cargar {monitor_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _block(key: str, post_time: int, title: str, text: str, flags: str = "0x00000000",
           pkg: str = "com.tuya.smart") -> str:
    return f"""NotificationRecord(0x01: pkg={pkg} id=1
    key={key}
    flags={flags}
    postTime={post_time}
    extras={{
      android.title=CharSequence ({title})
      android.text=CharSequence ({text})
    }}
"""


def _raw_dump(now_ms: int) -> str:
    raw: str = "Current Notification List:\n"
    # Servicio persistente de Tuya: se ignora por flags.
    raw += _block("svc", now_ms, "Tuya Smart", "Servicio en ejecución", flags="0x00000042")
    # Estado (online/offline/batería): se ignora por palabras negativas.
    raw += _block("off", now_ms, "Timbre", "Tuya: timbre desconectado")
    raw += _block("bat", now_ms, "Timbre", "Batería al 20%")
    # Otra app con texto de timbre: se ignora por paquete.
    raw += _block("other", now_ms, "Otra app", "Alguien está llamando", pkg="com.otra.app")
    # Toque viejo ya existente: será la línea base.
    raw += _block("oldring", now_ms - 3600_000, "Timbre", "Alguien está llamando")
    # Sección de archivo: se descarta antes de analizar.
    raw += "Archive (old notifications):\n"
    raw += _block("archived", now_ms - 7200_000, "Timbre", "Alguien está llamando")
    return raw


def _with_active(raw: str, extra: str) -> str:
    """Inserta una notificación en la lista activa (antes del archivo)."""
    marker: str = "Archive (old notifications):"
    if marker not in raw:
        return raw + extra
    active, archive = raw.split(marker, 1)
    return active + extra + marker + archive


def main() -> int:
    mod = _load_monitor()
    now_ms: int = int(time.time() * 1000)
    raw: str = _raw_dump(now_ms)

    # --- 1. Filtros del parser ---
    found: Dict[str, Any] = mod.list_ring_notifications(raw)
    print(f"Notificaciones válidas detectadas: {list(found.keys())}")
    if not found:
        print("FALLO: se esperaba el toque viejo (oldring) en la lista activa.")
        return 1
    joined: str = " ".join(found.keys())
    if "archived" in joined or "svc" in joined or "off" in joined or "bat" in joined or "other" in joined:
        print(f"FALLO: se colaron notificaciones que debían ignorarse: {joined}")
        return 1

    # --- 2. Monkeypatch de I/O ---
    current: List[str] = [raw]
    saved: Dict[str, int] = {}
    mod.read_notification_dump = lambda: current[0]
    mod.save_seen_notifications = lambda seen: saved.update(seen)

    # --- 3. Línea base: no dispara ---
    seen: Dict[str, int] = {}
    ring, seen, ready, text = mod.check_tuya_ring_notification(seen, False)
    print(f"Línea base: ring={ring} ready={ready} vistas={len(seen)}")
    if ring or not ready:
        print("FALLO: la primera lectura no debe disparar y debe quedar lista.")
        return 1

    # --- 4. Sin cambios: no dispara ---
    ring, seen, ready, text = mod.check_tuya_ring_notification(seen, True)
    print(f"Sin cambios: ring={ring}")
    if ring:
        print("FALLO: releyendo el mismo volcado no debe disparar.")
        return 1

    # --- 5. Toque nuevo y fresco: dispara ---
    current[0] = _with_active(raw, _block("newring", int(time.time() * 1000), "Timbre", "Alguien está llamando"))
    ring, seen, ready, text = mod.check_tuya_ring_notification(seen, True)
    print(f"Toque nuevo: ring={ring} texto={text!r}")
    if not ring or "llamando" not in text:
        print("FALLO: un toque nuevo y fresco debe disparar.")
        return 1

    # --- 6. Notificación nueva pero vieja: no dispara ---
    current[0] = _with_active(
        raw, _block("stale", int(time.time() * 1000) - 600_000, "Timbre", "Visita en puerta")
    )
    ring, seen, ready, text = mod.check_tuya_ring_notification(seen, True)
    print(f"Notificación vieja: ring={ring}")
    if ring:
        print("FALLO: una notificación nueva con postTime viejo no debe disparar.")
        return 1

    # --- 7. Notificación de servicio nueva con texto de timbre: no dispara ---
    current[0] = _with_active(
        raw,
        _block("newsvc", int(time.time() * 1000), "Timbre", "Alguien está llamando", flags="0x00000042"),
    )
    ring, seen, ready, text = mod.check_tuya_ring_notification(seen, True)
    print(f"Servicio nuevo: ring={ring}")
    if ring:
        print("FALLO: una notificación de servicio no debe disparar.")
        return 1

    print("OK: todas las pruebas del parser pasaron.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
