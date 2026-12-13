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


UI_XML: str = """<?xml version='1.0' encoding='UTF-8' standalone='yes' ?>
<hierarchy rotation="0">
  <node index="0" text="" resource-id="" class="android.widget.FrameLayout"
        package="com.android.systemui" content-desc="" bounds="[0,0][450,820]">
    <node index="1" text="Atender" resource-id="com.tuya.smart:id/btn_notification_accept"
          class="android.widget.Button" package="com.tuya.smart" content-desc=""
          bounds="[40,120][200,180]" />
    <node index="2" text="Colgar" resource-id="com.tuya.smart:id/btn_notification_reject"
          class="android.widget.Button" package="com.tuya.smart" content-desc=""
          bounds="[240,120][400,180]" />
    <node index="3" text="" resource-id="com.tuya.smart:id/camera_full_talk_btn"
          class="android.widget.ImageView" package="com.tuya.smart"
          content-desc="Pulse para hablar" bounds="[150,600][300,700]" />
  </node>
</hierarchy>
"""


def _focus_tests(mod: Any) -> bool:
    """`focused_activity()` debe devolver pkg/Actividad, no `Window{hex`."""
    import subprocess

    real_adb = mod.adb
    samples = [
        "  mCurrentFocus=Window{2cd1d71 u0 com.tuya.smart/com.thingclips.smart.camera.activity.NewDoorBellDirectCameraActivity}",
        "  mCurrentFocus=Window{fc3f5a9 u0 com.android.launcher3/com.android.launcher3.uioverrides.QuickstepLauncher}",
    ]
    try:
        for raw, expected in zip(
            samples,
            (
                "com.tuya.smart/com.thingclips.smart.camera.activity.NewDoorBellDirectCameraActivity",
                "com.android.launcher3/com.android.launcher3.uioverrides.QuickstepLauncher",
            ),
        ):
            mod.adb = lambda args, timeout=4.0, _raw=raw: subprocess.CompletedProcess(
                args, 0, _raw + "\nFailed to write while dumping service window: Broken pipe", ""
            )
            got = mod.focused_activity()
            if got != expected:
                print(f"FALLO: focused_activity() devolvió {got!r}, se esperaba {expected!r}")
                return False
            if "NewDoorBell" in expected and not mod.call_screen_visible():
                print("FALLO: call_screen_visible() no detectó la actividad de llamada.")
                return False
    finally:
        mod.adb = real_adb

    print("OK: focused_activity() parsea Window{id u0 pkg/Actividad}.")
    return True


def _ui_tests(mod: Any) -> bool:
    """Pruebas offline de los selectores de nodo (UI Automator)."""
    answer = mod.find_node(UI_XML, mod.ANSWER_SELECTORS)
    if not answer or "btn_notification_accept" not in answer["id"]:
        print(f"FALLO: no se encontró 'Atender' por resource-id: {answer}")
        return False
    if mod.node_center(answer) != (120, 150):
        print(f"FALLO: centro de 'Atender' incorrecto: {mod.node_center(answer)}")
        return False

    ptt = mod.find_node(UI_XML, mod.PTT_SELECTORS)
    if not ptt or "camera_full_talk_btn" not in ptt["id"]:
        print(f"FALLO: no se encontró el PTT: {ptt}")
        return False
    if mod.node_center(ptt) != (225, 650):
        print(f"FALLO: centro del PTT incorrecto: {mod.node_center(ptt)}")
        return False

    hangup = mod.find_node(UI_XML, mod.HANGUP_SELECTORS)
    if not hangup or "btn_notification_reject" not in hangup["id"]:
        print(f"FALLO: no se encontró 'Colgar': {hangup}")
        return False

    missing = mod.find_node("<hierarchy rotation='0'></hierarchy>", mod.ANSWER_SELECTORS)
    if missing is not None:
        print(f"FALLO: un XML vacío no debe devolver nodo: {missing}")
        return False

    # Sin resource-id: debe caer al texto visible (español e inglés).
    for label in ("Atender", "Answer"):
        text_xml = (
            "<hierarchy rotation='0'><node text='%s' resource-id='systemui:row' "
            "content-desc='' bounds='[10,20][110,80]'/></hierarchy>" % label
        )
        node = mod.find_node(text_xml, mod.ANSWER_SELECTORS)
        if not node:
            print(f"FALLO: no se encontró 'Atender' por texto {label!r}")
            return False
        if mod.node_center(node) != (60, 50):
            print(f"FALLO: centro por texto incorrecto para {label!r}: {mod.node_center(node)}")
            return False

    print("OK: selectores de nodo (id, texto es/en, centro, ausencia).")
    return True


def _parser_edge_tests(mod: Any, raw: str, current: List[str]) -> bool:
    """postTime=0 y re-timbre con la misma clave."""
    now_ms: int = int(time.time() * 1000)

    # Timestamp por otros campos cuando postTime=0.
    plain = _block("notime", 0, "Timbre", "Dispositivo llamando")
    if mod.notification_timestamp(plain) != 0:
        print("FALLO: sin hora real, notification_timestamp debe devolver 0.")
        return False
    with_when = plain.replace("postTime=0", f"postTime=0\n    when={now_ms}")
    if mod.notification_timestamp(with_when) != now_ms:
        print(f"FALLO: 'when' no se usó como respaldo: {mod.notification_timestamp(with_when)}")
        return False
    seconds_block = plain.replace("postTime=0", "postTime=0\n    when=1700000000")
    if mod.notification_timestamp(seconds_block) != 1700000000000:
        print("FALLO: los segundos no se convirtieron a milisegundos.")
        return False

    # Reiniciar línea base para aislar estas pruebas.
    seen: Dict[str, int] = {}
    current[0] = raw
    mod.check_tuya_ring_notification(seen, False)

    # postTime=0 nueva: debe disparar.
    no_time_block = _block("notime2", 0, "Timbre", "Dispositivo llamando")
    current[0] = _with_active(raw, no_time_block)
    ring, seen, ready, text = mod.check_tuya_ring_notification(seen, True)
    print(f"postTime=0 nuevo: ring={ring}")
    if not ring:
        print("FALLO: una notificación nueva sin postTime debe disparar.")
        return False

    # Repetida mientras sigue activa: no vuelve a disparar.
    ring, seen, ready, text = mod.check_tuya_ring_notification(seen, True)
    if ring:
        print("FALLO: la misma notificación no debe disparar dos veces seguidas.")
        return False

    # Desaparece y reaparece (segundo timbre con la misma clave): dispara.
    current[0] = raw
    mod.check_tuya_ring_notification(seen, True)
    current[0] = _with_active(raw, no_time_block)
    ring, seen, ready, text = mod.check_tuya_ring_notification(seen, True)
    print(f"Re-timbre misma clave: ring={ring}")
    if not ring:
        print("FALLO: un segundo timbre con la misma clave debe volver a disparar.")
        return False

    print("OK: postTime=0, 'when' y re-timbre.")
    return True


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

    # --- 8. postTime=0, 'when' y re-timbre ---
    if not _parser_edge_tests(mod, raw, current):
        return 1

    # --- 9. Selectores de nodo de la UI ---
    if not _ui_tests(mod):
        return 1

    # --- 10. Detección de la actividad con foco ---
    if not _focus_tests(mod):
        return 1

    print("OK: todas las pruebas del parser pasaron.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
