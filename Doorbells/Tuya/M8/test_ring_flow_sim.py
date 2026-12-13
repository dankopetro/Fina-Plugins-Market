#!/usr/bin/env python3
"""Prueba VIRTUAL del ciclo del timbre (sin Waydroid, ADB ni timbre físico).

Simula `adb` con capturas reales de UI Automator grabadas durante una llamada
real (`testdata/shade_ring.xml` y `testdata/call_screen.xml`) y ejecuta
`ring_answer_flow()` completo. Verifica que:

- El toque de "Atender" cae en el centro del nodo `btn_notification_accept`.
- El PTT se presiona en el centro del nodo (`fl_accept`), no en píxeles fijos.
- El `UP` del PTT se emite en el mismo punto.
- El "Colgar" cae en el centro de `tv_doorbell_close`.
- Los controles ocultos se revelan con un toque central (no apuntando a botones).
- El orden es: atender → PTT DOWN → voz → PTT UP → colgar.

Uso:  python3 test_ring_flow_sim.py
"""

import importlib.util
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


HERE: Path = Path(__file__).resolve().parent
TESTDATA: Path = HERE / "testdata"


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


class FakeAndroid:
    """Android virtual: estados home → sombra → llamada, con registros de taps."""

    def __init__(self, shade_xml: str, call_xml: str, hidden_first: bool = False) -> None:
        self.shade_xml: str = shade_xml
        self.call_xml: str = call_xml
        self.hidden_first: bool = hidden_first
        self.revealed: bool = not hidden_first
        self.shade_open: bool = False
        self.call_active: bool = False
        self.dumps: int = 0
        self.taps: List[Tuple[int, int]] = []
        self.events: List[str] = []
        self.accept_center: Tuple[int, int] = _center(shade_xml, "com.tuya.smart:id/btn_notification_accept")
        self.close_center: Tuple[int, int] = _center(call_xml, "com.tuya.smart:id/tv_doorbell_close")

    # --- vista actual ---
    def _current_xml(self) -> str:
        if self.shade_open:
            return self.shade_xml
        if self.call_active:
            if not self.revealed:
                return (
                    '<?xml version="1.0" encoding="UTF-8"?><hierarchy rotation="0">'
                    '<node index="0" text="" resource-id="com.tuya.smart:id/camera_video_view"'
                    ' class="android.view.SurfaceView" package="com.tuya.smart" content-desc=""'
                    ' bounds="[0,241][450,578]" /></hierarchy>'
                )
            return self.call_xml
        return (
            '<?xml version="1.0" encoding="UTF-8"?><hierarchy rotation="0">'
            '<node index="0" text="Inicio" resource-id="com.android.launcher3:id/workspace"'
            ' class="android.widget.FrameLayout" package="com.android.launcher3" content-desc=""'
            ' bounds="[0,0][450,820]" /></hierarchy>'
        )

    def _near(self, x: int, y: int, point: Tuple[int, int], tol: int = 6) -> bool:
        return abs(x - point[0]) <= tol and abs(y - point[1]) <= tol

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
            pkg = "com.tuya.smart" if self.call_active else "com.android.launcher3"
            return ok(f"  mCurrentFocus=Window{{1 u0 {pkg}/.Activity}}")
        if joined.startswith("shell wm size"):
            return ok("Physical size: 450x820")
        if joined.startswith("shell pidof com.tuya.smart"):
            return ok("1234")
        if joined.startswith("shell input tap"):
            x, y = int(args[-2]), int(args[-1])
            self.taps.append((x, y))
            self.events.append(f"tap:{x},{y}")
            if self.shade_open and self._near(x, y, self.accept_center):
                self.shade_open = False
                self.call_active = True
                self.events.append("answered")
            elif self.call_active and not self.revealed and self._near(x, y, (225, 410)):
                self.revealed = True
                self.events.append("revealed")
            elif self.call_active and self._near(x, y, self.close_center):
                self.call_active = False
                self.events.append("hung_up")
            return ok()
        if joined.startswith("shell input motionevent"):
            direction = args[-3]
            x, y = int(args[-2]), int(args[-1])
            self.events.append(f"ptt_{direction}:{x},{y}")
            return ok()
        return ok()

    # --- utilidades de verificación ---
    def offset_from(self, point: Tuple[int, int]) -> int:
        return max(abs(x - point[0]) for x, y in self.taps)


def _install(monitor: Any, fake: FakeAndroid) -> Dict[str, Any]:
    """Reemplaza dependencias externas del monitor por dobles de prueba."""
    captured: Dict[str, Any] = {"speak": [], "diag": [], "notify": []}

    monkeypatch = [
        ("adb", fake),
        ("speak_local", lambda text: captured["speak"].append(text)),
        ("route_virtual_mic", lambda: None),
        ("api_notify", lambda endpoint, data: captured["notify"].append((endpoint, data))),
        ("save_ui_diagnostics", lambda tag, xml, extra="": captured["diag"].append(tag)),
        ("ensure_screen_awake", lambda: None),
        ("cleanup_tuya", lambda: captured["notify"].append(("cleanup_home", {}))),
    ]
    for name, value in monkeypatch:
        setattr(monitor, name, value)

    # Ring flow espera 20 s reales antes de colgar; en la simulación no.
    monitor.time.sleep = lambda *_: None
    return captured


def test_ciclo_completo() -> None:
    monitor = _load_monitor()
    shade = (TESTDATA / "shade_ring.xml").read_text(encoding="utf-8")
    call = (TESTDATA / "call_screen.xml").read_text(encoding="utf-8")
    fake = FakeAndroid(shade, call)
    captured = _install(monitor, fake)
    monitor.WAYDROID_ADB_DEFAULT = "192.168.240.112:5555"

    monitor.ring_answer_flow()

    accept = _center(shade, "com.tuya.smart:id/btn_notification_accept")
    ptt = _center(call, "com.tuya.smart:id/fl_accept")
    hang = _center(call, "com.tuya.smart:id/tv_doorbell_close")

    assert fake.taps[0] == accept, f"Atender debía tocar {accept}, tocó {fake.taps[0]}"
    assert f"ptt_DOWN:{ptt[0]},{ptt[1]}" in fake.events, f"PTT DOWN esperado en {ptt}: {fake.events}"
    assert f"ptt_UP:{ptt[0]},{ptt[1]}" in fake.events, f"PTT UP esperado en {ptt}: {fake.events}"
    assert fake.taps[-1] == hang, f"Colgar debía tocar {hang}, tocó {fake.taps[-1]}"

    order = [e for e in fake.events if e in ("answered", "hung_up") or e.startswith("ptt_")]
    assert order == ["answered", f"ptt_DOWN:{ptt[0]},{ptt[1]}", f"ptt_UP:{ptt[0]},{ptt[1]}", "hung_up"], order

    assert captured["speak"], "No se emitió la voz de Fina"
    assert "atendido" in captured["speak"][0].lower(), captured["speak"][0]
    assert not [d for d in captured["diag"] if "failed" in d], f"Hubo diagnósticos de fallo: {captured['diag']}"
    assert all(
        min(abs(x - accept[0]) for x, y in fake.taps) < 6
        or min(abs(x - ptt[0]) for x, y in fake.taps) < 6
        or min(abs(x - hang[0]) for x, y in fake.taps) < 6
        for x, y in fake.taps
    ), f"Algún tap no fue al centro de un nodo: {fake.taps}"

    print(f"OK ciclo completo: atender={accept} ptt={ptt} colgar={hang}")


def test_controles_ocultos() -> None:
    monitor = _load_monitor()
    shade = (TESTDATA / "shade_ring.xml").read_text(encoding="utf-8")
    call = (TESTDATA / "call_screen.xml").read_text(encoding="utf-8")
    fake = FakeAndroid(shade, call, hidden_first=True)
    captured = _install(monitor, fake)
    monitor.WAYDROID_ADB_DEFAULT = "192.168.240.112:5555"

    monitor.ring_answer_flow()

    hang = _center(call, "com.tuya.smart:id/tv_doorbell_close")
    ptt = _center(call, "com.tuya.smart:id/fl_accept")
    accept = _center(shade, "com.tuya.smart:id/btn_notification_accept")
    assert fake.taps[-1] == hang, f"Con controles ocultos, colgar debía tocar {hang}: {fake.taps}"
    assert any(f"ptt_DOWN:{ptt[0]},{ptt[1]}" == e for e in fake.events), fake.events
    # El toque de revelado es el centro geométrico de la pantalla, no un botón.
    reveals = [(x, y) for x, y in fake.taps if (x, y) not in (hang, ptt, accept)]
    assert reveals and all((x, y) == (225, 410) for x, y in reveals), f"Revelado inesperado: {reveals}"
    print(f"OK controles ocultos: revelado={reveals[0]} colgar={hang}")


def test_colgar_sin_nodo() -> None:
    """Si el nodo de colgar nunca aparece, el respaldo debe ser proporcional."""
    monitor = _load_monitor()
    shade = (TESTDATA / "shade_ring.xml").read_text(encoding="utf-8")
    call = (TESTDATA / "call_screen.xml").read_text(encoding="utf-8")
    fake = FakeAndroid(shade, call)
    _install(monitor, fake)

    original = monitor.ui_dump
    monitor.ui_dump = lambda timeout=6.0: (
        '<?xml version="1.0"?><hierarchy rotation="0">'
        '<node index="0" text="" resource-id="com.tuya.smart:id/camera_video_view"'
        ' class="android.view.SurfaceView" package="com.tuya.smart" content-desc=""'
        ' bounds="[0,241][450,578]" /></hierarchy>'
    )
    try:
        result = monitor.hang_up_doorbell()
    finally:
        monitor.ui_dump = original

    assert result is False, "Debe reportar fallo cuando no hay nodo"
    assert fake.taps, "Debe haber un tap de respaldo"
    x, y = fake.taps[-1]
    assert abs(x - int(450 * 0.25)) <= 2 and abs(y - int(820 * 0.90)) <= 2, (
        f"El respaldo debía ser proporcional (112,738), fue ({x},{y})"
    )
    print(f"OK colgar sin nodo: respaldo proporcional ({x},{y})")


def _strip_ptt_nodes(xml: str) -> str:
    """Quita los nodos de PTT conservando un XML válido (con hijos y cierres)."""
    import xml.etree.ElementTree as ET

    root = ET.fromstring(xml)
    parents = {child: parent for parent in root.iter() for child in parent}
    for elem in list(root.iter("node")):
        rid = elem.attrib.get("resource-id", "")
        if rid.endswith("fl_accept") or rid.endswith("speaker_accept"):
            parents[elem].remove(elem)
    return ET.tostring(root, encoding="unicode")


def test_sin_ptt_no_rompe() -> None:
    """Una UI sin botón de hablar no debe romper el ciclo ni dejar de colgar."""
    monitor = _load_monitor()
    shade = (TESTDATA / "shade_ring.xml").read_text(encoding="utf-8")
    call = (TESTDATA / "call_screen.xml").read_text(encoding="utf-8")
    without_ptt = _strip_ptt_nodes(call)
    fake = FakeAndroid(shade, without_ptt)
    captured = _install(monitor, fake)
    monitor.WAYDROID_ADB_DEFAULT = "192.168.240.112:5555"

    monitor.ring_answer_flow()

    assert "ptt_failed" in captured["diag"], captured["diag"]
    assert fake.taps[-1] == _center(without_ptt, "com.tuya.smart:id/tv_doorbell_close")
    print("OK sin nodo PTT: diagnóstico ptt_failed y colgado por nodo")


if __name__ == "__main__":
    test_ciclo_completo()
    test_controles_ocultos()
    test_colgar_sin_nodo()
    test_sin_ptt_no_rompe()
    print("OK: prueba virtual del ciclo del timbre completa.")
