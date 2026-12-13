#!/usr/bin/env python3
"""Prueba VIRTUAL del ciclo del timbre (sin Waydroid, ADB ni timbre físico).

Simula `adb` con capturas REALES de UI Automator y ejecuta
`ring_answer_flow()` completo. Verifica que:

- En llamada entrante el botón verde está `enabled=false` (spinner) y NO se
  toca hasta que se habilita (~3 s en el timbre real, 2026-12-13).
- El toque de "Atender" cae en el centro del nodo (`speaker_accept` en la
  pantalla de llamada, `btn_notification_accept` en la sombra).
- El PTT es `fl_single_talk` ("Mantener para hablar") de la UI conectada,
  presionado con `motionevent DOWN`/`UP` en el centro del nodo.
- El "Colgar" cae en el centro de `tv_doorbell_close`, que en llamada
  conectada se mueve a la izquierda de la barra.
- Los controles ocultos se revelan con un toque central (no apuntando a botones).
- El orden es: atender → PTT DOWN → voz → PTT UP → colgar.
- Nunca se toca un nodo deshabilitado ni la barra del PTT al colgar.

Uso:  python3 test_ring_flow_sim.py
"""

import importlib.util
import re
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


HERE: Path = Path(__file__).resolve().parent
TESTDATA: Path = HERE / "testdata"

CALL_ACTIVITY: str = "com.tuya.smart/NewDoorBellDirectCameraActivity"


def _load_monitor() -> Any:
    monitor_path: Path = HERE / "monitor_ergen.py"
    spec = importlib.util.spec_from_file_location("monitor_ergen_sim", monitor_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"No se pudo cargar {monitor_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _center(xml: str, resource_id: str) -> Tuple[int, int]:
    match = re.search(
        r'resource-id="' + re.escape(resource_id) + r'"[^>]*bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"',
        xml,
    )
    if not match:
        raise AssertionError(f"{resource_id} no está en el XML de prueba")
    x1, y1, x2, y2 = (int(v) for v in match.groups())
    return ((x1 + x2) // 2, (y1 + y2) // 2)


def _disable_enabled(xml: str, resource_id: str) -> str:
    """Devuelve el XML con `enabled=false` en el nodo indicado (como Tuya)."""
    return re.sub(
        r'(resource-id="' + re.escape(resource_id) + r'"[^>]*?)enabled="true"',
        r'\1enabled="false"',
        xml,
    )


HOME_XML: str = (
    '<?xml version="1.0" encoding="UTF-8"?><hierarchy rotation="0">'
    '<node index="0" text="Inicio" resource-id="com.android.launcher3:id/workspace"'
    ' class="android.widget.FrameLayout" package="com.android.launcher3" content-desc=""'
    ' bounds="[0,0][450,820]" /></hierarchy>'
)

HIDDEN_XML: str = (
    '<?xml version="1.0" encoding="UTF-8"?><hierarchy rotation="0">'
    '<node index="0" text="" resource-id="com.tuya.smart:id/camera_video_view"'
    ' class="android.view.SurfaceView" package="com.tuya.smart" content-desc=""'
    ' bounds="[0,241][450,578]" /></hierarchy>'
)


class FakeAndroid:
    """Android virtual: home → llamada entrante → conectada → home.

    Modela el comportamiento medido en vivo:
      * `speaker_accept` nace deshabilitado y se habilita tras `enable_after`
        lecturas de UI (spinner de negociación del canal).
      * Al tocar el botón habilitado la llamada pasa a "conectada" tras
        `connect_after` lecturas, donde viven `tv_call_timer`,
        `fl_single_talk` y el `tv_doorbell_close` desplazado.
    """

    def __init__(
        self,
        shade_xml: str,
        call_xml: str,
        connected_xml: str,
        phase: str = "home",
        hidden_first: bool = False,
        enable_after: int = 3,
        connect_after: int = 2,
    ) -> None:
        self.shade_xml: str = shade_xml
        self.call_xml: str = call_xml
        self.call_disabled_xml: str = _disable_enabled(
            call_xml, "com.tuya.smart:id/speaker_accept"
        )
        self.connected_xml: str = connected_xml
        self.phase: str = phase
        self.hidden_first: bool = hidden_first
        self.revealed: bool = not hidden_first
        self.enable_after: int = enable_after
        self.connect_after: int = connect_after
        self.shade_open: bool = False
        self.call_dumps: int = 0
        self.connect_dumps: int = 0
        self.connected_dumps: int = 0
        self.accept_enabled: bool = False
        self.answered: bool = phase == "connected"
        self.taps: List[Tuple[int, int]] = []
        self.events: List[str] = []
        self.accept_center: Tuple[int, int] = _center(
            call_xml, "com.tuya.smart:id/speaker_accept"
        )
        self.shade_center: Tuple[int, int] = _center(
            shade_xml, "com.tuya.smart:id/btn_notification_accept"
        )
        self.ptt_center: Tuple[int, int] = self._optional_center(
            connected_xml, "com.tuya.smart:id/fl_single_talk", (259, 749)
        )
        self.close_center: Tuple[int, int] = _center(
            connected_xml, "com.tuya.smart:id/tv_doorbell_close"
        )

    # --- vista actual ---
    @property
    def in_call(self) -> bool:
        return self.phase in ("call", "connected")

    def _current_xml(self) -> str:
        if self.shade_open:
            return self.shade_xml
        if self.phase == "connected":
            # En la UI real los controles se ocultan solos unos segundos
            # después de conectar; el flujo debe revelarlos con un toque al
            # centro geométrico (nunca a ciegas sobre un botón).
            self.connected_dumps += 1
            if self.hidden_first and self.connected_dumps > 1 and not self.revealed:
                return HIDDEN_XML
            return self.connected_xml
        if self.phase == "call":
            # La pantalla ENTRANTE siempre muestra atender/colgar: no se oculta.
            self.call_dumps += 1
            if not self.accept_enabled and self.call_dumps >= self.enable_after:
                self.accept_enabled = True
                self.events.append("accept_enabled")
            if self.answered:
                self.connect_dumps += 1
                if self.connect_dumps >= self.connect_after:
                    self.phase = "connected"
                    self.events.append("connected")
                    return self.connected_xml
            return self.call_xml if self.accept_enabled else self.call_disabled_xml
        return HOME_XML

    def _near(self, x: int, y: int, point: Tuple[int, int], tol: int = 6) -> bool:
        return abs(x - point[0]) <= tol and abs(y - point[1]) <= tol

    @staticmethod
    def _optional_center(xml: str, resource_id: str, default: Tuple[int, int]) -> Tuple[int, int]:
        """Centro del nodo, o un valor por defecto si la UI de prueba no lo tiene."""
        try:
            return _center(xml, resource_id)
        except AssertionError:
            return default

    def __call__(self, args: List[str], timeout: float = 5.0) -> subprocess.CompletedProcess:
        joined: str = " ".join(args)
        ok = lambda out="": subprocess.CompletedProcess(args, 0, out, "")  # noqa: E731

        if joined.startswith("shell uiautomator dump"):
            return ok("UI hierchary dumped to: /sdcard/fina_ui.xml")
        if joined.startswith("shell cat "):
            return ok(self._current_xml())
        if joined.startswith("shell cmd statusbar expand-notifications"):
            self.shade_open = True
            self.events.append("expand_shade")
            return ok()
        if joined.startswith("shell cmd statusbar collapse"):
            self.shade_open = False
            return ok()
        if joined.startswith("shell dumpsys window"):
            if self.in_call:
                return ok(f"  mCurrentFocus=Window{{1 u0 {CALL_ACTIVITY}}}")
            return ok("  mCurrentFocus=Window{1 u0 com.android.launcher3/.Launcher}")
        if joined.startswith("shell wm size"):
            return ok("Physical size: 450x820")
        if joined.startswith("shell pidof com.tuya.smart"):
            return ok("1234")
        if joined.startswith("shell input tap"):
            x, y = int(args[-2]), int(args[-1])
            self.taps.append((x, y))
            self.events.append(f"tap:{x},{y}")
            if self.shade_open and self._near(x, y, self.shade_center):
                self.shade_open = False
                self.phase = "call"
                self.answered = True
                self.events.append("answered_shade")
            elif self.in_call and not self.revealed and self._near(x, y, (225, 410)):
                self.revealed = True
                self.events.append("revealed")
            elif self.phase == "call" and self._near(x, y, self.accept_center):
                if self.accept_enabled:
                    self.answered = True
                    self.events.append("answered")
                else:
                    # Tocar un nodo deshabilitado: Android lo descarta.
                    self.events.append("tap_disabled")
            elif self.phase == "connected" and self._near(x, y, self.close_center):
                self.phase = "home"
                self.events.append("hung_up")
            elif self.in_call and self._near(x, y, self.ptt_center):
                self.events.append("tap_ptt")
            return ok()
        if joined.startswith("shell input motionevent"):
            direction = args[-3]
            x, y = int(args[-2]), int(args[-1])
            self.events.append(f"ptt_{direction}:{x},{y}")
            return ok()
        return ok()


def _fake_screencap_state(fake: FakeAndroid) -> str:
    """Doble de _screencap_state(): deriva el estado del XML actual del fake."""
    import re as _re

    xml = fake._current_xml()
    if "tv_call_timer" in xml or "fl_single_talk" in xml:
        return "connected"
    m = _re.search(r'(?:speaker_accept|btn_notification_accept)"[^>]*enabled="([^"]+)"', xml)
    if m:
        return "incoming_enabled" if m.group(1) == "true" else "incoming_disabled"
    return "unknown"


def _install(monitor: Any, fake: FakeAndroid) -> Dict[str, Any]:
    """Reemplaza dependencias externas del monitor por dobles de prueba."""
    captured: Dict[str, Any] = {"speak": [], "diag": [], "notify": [], "synth": [], "play": []}

    monkeypatch = [
        ("adb", fake),
        ("speak_local", lambda text: captured["speak"].append(text)),
        ("route_virtual_mic", lambda: True),
        ("restore_default_source", lambda: (fake.events.append("restore_source"), captured["notify"].append(("restore_source", {})))[1]),
        ("_screencap_state", lambda: _fake_screencap_state(fake)),
        (
            "synthesize_doorbell_voice",
            lambda text: (captured["synth"].append(text), "fake.wav")[1],
        ),
        (
            "play_to_virtual_sink",
            lambda wav: (fake.events.append("play_virtual_sink"), captured["play"].append(wav), True)[2],
        ),
        ("api_notify", lambda endpoint, data: captured["notify"].append((endpoint, data))),
        ("save_ui_diagnostics", lambda tag, xml, extra="": captured["diag"].append(tag)),
        ("ensure_screen_awake", lambda: None),
        ("cleanup_tuya", lambda: captured["notify"].append(("cleanup_home", {}))),
    ]
    for name, value in monkeypatch:
        setattr(monitor, name, value)

    # El flujo real espera segundos entre pasos; en la simulación no.
    monitor.time.sleep = lambda *_: None
    monitor.WAYDROID_ADB_DEFAULT = "192.168.240.112:5555"
    return captured


def _fixtures() -> Tuple[str, str, str]:
    shade = (TESTDATA / "shade_ring.xml").read_text(encoding="utf-8")
    call = (TESTDATA / "call_screen.xml").read_text(encoding="utf-8")
    connected = (TESTDATA / "call_connected.xml").read_text(encoding="utf-8")
    return shade, call, connected


def test_ciclo_completo() -> None:
    """Atender desde la sombra → conectada → PTT → colgar, todo por nodo."""
    monitor = _load_monitor()
    shade, call, connected = _fixtures()
    fake = FakeAndroid(shade, call, connected, phase="home")
    captured = _install(monitor, fake)

    monitor.ring_answer_flow()

    shade_accept = _center(shade, "com.tuya.smart:id/btn_notification_accept")
    ptt = _center(connected, "com.tuya.smart:id/fl_single_talk")
    hang = _center(connected, "com.tuya.smart:id/tv_doorbell_close")

    assert fake.taps[0] == shade_accept, f"Atender debía tocar {shade_accept}, tocó {fake.taps[0]}"
    assert f"ptt_DOWN:{ptt[0]},{ptt[1]}" in fake.events, f"PTT DOWN esperado en {ptt}: {fake.events}"
    assert f"ptt_UP:{ptt[0]},{ptt[1]}" in fake.events, f"PTT UP esperado en {ptt}: {fake.events}"
    assert fake.taps[-1] == hang, f"Colgar debía tocar {hang}, tocó {fake.taps[-1]}"
    assert "tap_disabled" not in fake.events, f"Se tocó un nodo deshabilitado: {fake.events}"
    assert "tap_ptt" not in fake.events, f"Se tocó la barra del PTT: {fake.events}"

    order = [
        e
        for e in fake.events
        if e in ("answered_shade", "connected", "hung_up", "play_virtual_sink", "restore_source") or e.startswith("ptt_")
    ]
    assert order == [
        "answered_shade",
        "connected",
        f"ptt_DOWN:{ptt[0]},{ptt[1]}",
        "restore_source",
        "play_virtual_sink",
        f"ptt_UP:{ptt[0]},{ptt[1]}",
        "restore_source",
        "hung_up",
    ], order

    # La voz se sintetiza a WAV y se reproduce al sink virtual CON el PTT
    # presionado (real 12:11: utils.speak llegaba tarde y sonaba por aplay).
    assert captured["synth"] and "atendido" in captured["synth"][0].lower(), captured["synth"]
    assert captured["play"] == ["fake.wav"], captured["play"]
    assert not captured["speak"], f"No debía caer al fallback utils: {captured['speak']}"
    assert not [d for d in captured["diag"] if "failed" in d], f"Hubo diagnósticos de fallo: {captured['diag']}"

    print(f"OK ciclo completo: atender={shade_accept} ptt={ptt} colgar={hang}")


def test_espera_hasta_habilitado() -> None:
    """La pantalla de llamada abre con el botón deshabilitado: no se toca aún."""
    monitor = _load_monitor()
    shade, call, connected = _fixtures()
    # Empieza ya en la pantalla de llamada, botón deshabilitado 3 lecturas.
    fake = FakeAndroid(shade, call, connected, phase="call", enable_after=3, connect_after=1)
    captured = _install(monitor, fake)

    monitor.ring_answer_flow()

    accept = _center(call, "com.tuya.smart:id/speaker_accept")
    ptt = _center(connected, "com.tuya.smart:id/fl_single_talk")
    assert "accept_enabled" in fake.events, f"Nunca se habilitó el botón: {fake.events}"
    assert "tap_disabled" not in fake.events, f"Se tocó antes de habilitarse: {fake.events}"
    assert fake.taps[0] == accept, f"Primer toque debía ser {accept}: {fake.taps}"
    assert f"ptt_DOWN:{ptt[0]},{ptt[1]}" in fake.events, fake.events
    assert captured["synth"] and "atendido" in captured["synth"][0].lower(), captured["synth"]
    assert captured["play"] == ["fake.wav"], captured["play"]
    print(f"OK espera enabled: primer toque={accept} tras habilitarse")


def test_controles_ocultos() -> None:
    """Con controles que se ocultan tras conectar, el PTT se presiona desde
    el dump de conexión (visibles en ese instante) sin volcado extra; el
    revelado por toque al centro queda como respaldo de wait_for_node."""
    monitor = _load_monitor()
    shade, call, connected = _fixtures()
    fake = FakeAndroid(shade, call, connected, phase="call", hidden_first=True, enable_after=1)
    _install(monitor, fake)

    monitor.ring_answer_flow()

    ptt = _center(connected, "com.tuya.smart:id/fl_single_talk")
    hang = _center(connected, "com.tuya.smart:id/tv_doorbell_close")
    assert fake.taps[-1] == hang, f"Colgar debía tocar {hang}: {fake.taps}"
    assert f"ptt_DOWN:{ptt[0]},{ptt[1]}" in fake.events, fake.events
    # El dump de conexión todavía mostraba los controles: no hizo falta revelar.
    assert "revealed" not in fake.events, f"No debía revelar si ya presionó visible: {fake.events}"
    print(f"OK controles ocultos: PTT desde dump de conexión colgar={hang}")


def test_colgar_sin_nodo() -> None:
    """Si el nodo de colgar nunca aparece, el respaldo no debe pulsar el PTT."""
    monitor = _load_monitor()
    shade, call, connected = _fixtures()
    fake = FakeAndroid(shade, call, connected, phase="connected")
    _install(monitor, fake)

    original = monitor.ui_dump
    monitor.ui_dump = lambda timeout=6.0, attempts=2: HIDDEN_XML
    try:
        result = monitor.hang_up_doorbell()
    finally:
        monitor.ui_dump = original

    assert result is False, "Debe reportar fallo cuando no hay nodo"
    assert fake.taps, "Debe haber un tap de respaldo"
    x, y = fake.taps[-1]
    assert abs(x - int(450 * 0.09)) <= 2 and abs(y - int(820 * 0.91)) <= 2, (
        f"El respaldo debía ser proporcional a la izquierda (40,746), fue ({x},{y})"
    )
    ptt = _center(connected, "com.tuya.smart:id/fl_single_talk")
    assert not fake._near(x, y, ptt, tol=20), f"El respaldo cayó sobre el PTT: ({x},{y})"
    print(f"OK colgar sin nodo: respaldo seguro ({x},{y})")


def _strip_ptt_nodes(xml: str) -> str:
    """Quita los nodos de PTT conservando un XML válido (con hijos y cierres)."""
    import xml.etree.ElementTree as ET

    root = ET.fromstring(xml)
    parents = {child: parent for parent in root.iter() for child in parent}
    targets = (
        "fl_single_talk",
        "ll_single_talk_button",
        "iv_single_talk_icon",
        "tv_single_talk",
        "fl_accept",
        "speaker_accept",
    )
    for elem in list(root.iter("node")):
        rid = elem.attrib.get("resource-id", "")
        if any(rid.endswith(name) for name in targets):
            parents[elem].remove(elem)
    return ET.tostring(root, encoding="unicode")


def test_sin_ptt_no_rompe() -> None:
    """Una UI sin botón de hablar no debe romper el ciclo ni dejar de colgar."""
    monitor = _load_monitor()
    shade, call, connected = _fixtures()
    without_ptt = _strip_ptt_nodes(connected)
    fake = FakeAndroid(shade, call, without_ptt, phase="connected")
    captured = _install(monitor, fake)

    monitor.ring_answer_flow()

    assert "ptt_failed" in captured["diag"], captured["diag"]
    assert not captured["play"], f"Sin PTT no debía reproducirse voz: {captured['play']}"
    assert fake.taps[-1] == _center(without_ptt, "com.tuya.smart:id/tv_doorbell_close")
    assert "hung_up" in fake.events, fake.events
    print("OK sin nodo PTT: diagnóstico ptt_failed y colgado por nodo")


ANR_XML: str = (
    '<?xml version="1.0" encoding="UTF-8"?><hierarchy rotation="0">'
    '<node index="0" text="" resource-id="" class="android.widget.FrameLayout"'
    ' package="android" content-desc="" bounds="[0,0][450,820]">'
    '<node index="1" text="Tuya no responde" resource-id="android:id/alertTitle"'
    ' class="android.widget.TextView" package="android" content-desc="" bounds="[56,326][393,358]" />'
    '<node index="2" text="Cerrar app" resource-id="android:id/aerr_close"'
    ' class="android.widget.Button" package="android" content-desc="" clickable="true"'
    ' enabled="true" bounds="[29,375][420,429]" />'
    '<node index="3" text="Esperar" resource-id="android:id/aerr_wait"'
    ' class="android.widget.Button" package="android" content-desc="" clickable="true"'
    ' enabled="true" bounds="[29,429][420,483]" />'
    '</node></hierarchy>'
)


def test_anr_se_recupera() -> None:
    """Con "Tuya no responde" no se puede tocar nada: hay que recuperar la app."""
    monitor = _load_monitor()
    shade, call, connected = _fixtures()
    fake = FakeAndroid(shade, call, connected, phase="connected")
    _install(monitor, fake)

    original = monitor.ui_dump
    monitor.ui_dump = lambda timeout=6.0, attempts=2: ANR_XML
    try:
        assert monitor.answer_doorbell() is False, "Con ANR no debe reportar atendido"
        wait_c = _center(ANR_XML, "android:id/aerr_wait")
        close_c = _center(ANR_XML, "android:id/aerr_close")
        assert fake.taps[:2] == [wait_c, close_c], (
            f"Debía intentar 'Esperar' y luego 'Cerrar app': {fake.taps[:2]}"
        )

        fake.taps.clear()
        assert monitor.hang_up_doorbell() is True, "Colgar con ANR debe cerrar la app"
        assert fake.taps and fake.taps[0] == wait_c, f"Colgar debía recuperar primero: {fake.taps}"
    finally:
        monitor.ui_dump = original

    print("OK ANR: recupera con 'Esperar'/'Cerrar app' y no toca a ciegas")


if __name__ == "__main__":
    test_ciclo_completo()
    test_espera_hasta_habilitado()
    test_controles_ocultos()
    test_colgar_sin_nodo()
    test_sin_ptt_no_rompe()
    test_anr_se_recupera()
    print("OK: prueba virtual del ciclo del timbre completa.")
