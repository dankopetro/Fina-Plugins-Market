#!/usr/bin/env python3
import time
import subprocess
import os
import sys
import logging
import json
import re
import socket
import unicodedata
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Optional, Any, List, Dict, Tuple

# Configuración Base
CHECK_INTERVAL: float = 1.5
VIRTUAL_SINK_NAME: str = "FinaVoice"
# Tiempo de gracia tras el arranque: Android/Tuya publica sus notificaciones de
# servicio en este lapso y no deben interpretarse como un toque de timbre.
STARTUP_GRACE: float = 30.0
# Una notificación solo cuenta como toque si su postTime es realmente reciente.
RING_FRESH_MS: int = 30000
# Palabras que identifican un toque real en el texto visible de la notificación.
RING_KEYWORDS: Tuple[str, ...] = (
    "timbre", "doorbell", "visita", "visitante", "tocan", "tocó", "tocando",
    "llamando", "ring",
)
# Notificaciones de estado/movimiento de Tuya que NO son un toque de timbre.
IGNORE_KEYWORDS: Tuple[str, ...] = (
    "desconect", "offline", "sin conexión", "sin conexion", "en línea", "en linea",
    "online", "batería", "bateria", "battery", "actualiz", "update", "conectad",
    "movimiento", "motion", "temperatura", "humedad",
)
# Retención del estado persistido de notificaciones ya vistas (segundos).
NOTIF_STATE_MAX_AGE: int = 7 * 24 * 3600
NOTIF_STATE_MAX_ITEMS: int = 80
# --- Selectores UI Automator (Plan 2) -------------------------------------
# Formato: (resource-ids, textos visibles, content-descriptions).
# Los textos se comparan normalizados (minúsculas, sin acentos).
ANSWER_SELECTORS: Tuple[List[str], List[str], List[str]] = (
    [
        "com.tuya.smart:id/btn_notification_accept",
        "com.tuya.smart:id/speaker_accept_ll",
        "com.tuya.smart:id/speaker_accept",
        "com.tuya.smart:id/ivAnswer",
        "com.tuya.smart:id/accept_button",
    ],
    ["atender", "aceptar", "responder", "contestar", "answer", "accept"],
    ["atender", "answer"],
)
PTT_SELECTORS: Tuple[List[str], List[str], List[str]] = (
    [
        "com.tuya.smart:id/ll_single_talk_button",
        "com.tuya.smart:id/iv_single_talk_icon",
        "com.tuya.smart:id/camera_full_talk_btn",
        "com.tuya.smart:id/camera_full_talk_rl",
        "com.tuya.smart:id/camera_full_talking_btn",
        "com.tuya.smart:id/cl_press_to_talk_panel",
        # UI de llamada actual (doorbells con fl_accept): el botón de la
        # derecha es mantener-para-hablar; se pulsa por nodo, no por píxeles.
        "com.tuya.smart:id/fl_accept",
        "com.tuya.smart:id/speaker_accept",
    ],
    [
        "pulse para hablar", "mantener para hablar", "presionar para hablar",
        "hold to talk", "push to talk", "talk",
    ],
    ["pulse para hablar", "hold to talk", "talk"],
)
HANGUP_SELECTORS: Tuple[List[str], List[str], List[str]] = (
    [
        "com.tuya.smart:id/tv_doorbell_close",
        "com.tuya.smart:id/speaker_reject",
        "com.tuya.smart:id/btn_notification_reject",
        "com.tuya.smart:id/hang_up_button",
        "com.tuya.smart:id/ivHangup",
    ],
    ["colgar", "cortar", "finalizar", "hang up", "hangup", "reject"],
    ["colgar", "hang up"],
)
# Texto que identifica la fila de la notificación (fallback de toque).
RING_ROW_SELECTORS: Tuple[List[str], List[str], List[str]] = (
    [],
    [
        "dispositivo llamando", "timbre", "tocan", "tocando", "llamando",
        "visita", "doorbell", "calling",
    ],
    ["dispositivo llamando", "timbre", "doorbell", "calling"],
)
UI_DUMP_TMP: str = "/sdcard/fina_ui.xml"
# Campos usados para fechar una notificación cuando `postTime` viene en 0.
NOTIF_TIME_FIELDS: Tuple[str, ...] = (
    "postTime", "when", "mCreationTime", "creationTime",
    "mUpdateTimeMs", "updateTime", "mRankingTimeMs",
)
# Configurar logging profesional INMEDIATO
logging.basicConfig(level=logging.INFO, format='%(asctime)s [%(levelname)s] %(message)s')
logger = logging.getLogger("DoorbellMonitor")

WAYDROID_ADB_DEFAULT: str = "192.168.240.112:5555" # Placeholder

def get_waydroid_ip() -> str:
    """Detecta dinámicamente la IP de Waydroid para universalidad"""
    global WAYDROID_ADB_DEFAULT
    try:
        # 1. Intentar por comando oficial
        res = subprocess.run(["waydroid", "status"], capture_output=True, text=True, timeout=2)
        match = re.search(r"IP(?: address)?:\s+([\d\.]+)", res.stdout)
        if match: 
            ip = match.group(1)
            logger.info(f"✨ IP de Waydroid detectada (status): {ip}")
            WAYDROID_ADB_DEFAULT = f"{ip}:5555"
            return WAYDROID_ADB_DEFAULT
        
        # 2. Intentar por interfaz de red bridge
        res = subprocess.run(["ip", "-4", "addr", "show", "waydroid0"], capture_output=True, text=True, timeout=2)
        match = re.search(r"inet\s+([\d\.]+)", res.stdout)
        if match:
            # El bridge suele ser .1 y el container .112 o correlativo
            octetos = match.group(1).split(".")
            if len(octetos) >= 3:
                base = f"{octetos[0]}.{octetos[1]}.{octetos[2]}"
                ip = f"{base}.112"
                logger.info(f"🌐 IP de Waydroid estimada (bridge): {ip}")
                WAYDROID_ADB_DEFAULT = f"{ip}:5555"
                return WAYDROID_ADB_DEFAULT
    except Exception: pass
    logger.warning(f"⚠️ No se pudo detectar IP dinámica. Usando {WAYDROID_ADB_DEFAULT}")
    return WAYDROID_ADB_DEFAULT

def get_config_dir() -> str:
    """Obtiene el directorio de configuración de Fina siguiendo estándares XDG"""
    xdg_config = os.environ.get("XDG_CONFIG_HOME")
    if xdg_config:
        return str(Path(xdg_config) / "Fina")
    return str(Path.home() / ".config" / "Fina")

def get_settings_path() -> str:
    return os.path.join(get_config_dir(), "settings.json")

def get_setting(key: str, default: str = "") -> str:
    """Lee una clave de settings.json (sección apis o raíz)."""
    try:
        with open(get_settings_path(), "r", encoding="utf-8") as f:
            data: Dict[str, Any] = json.load(f)
        apis: Dict[str, Any] = data.get("apis", {}) or {}
        value: Any = apis.get(key) or data.get(key)
        return str(value) if value else default
    except Exception:
        return default

def update_settings_api(key: str, value: str) -> None:
    """Actualiza una clave en apis de settings.json preservando el resto."""
    path: str = get_settings_path()
    try:
        with open(path, "r", encoding="utf-8") as f:
            data: Dict[str, Any] = json.load(f)
        apis: Dict[str, Any] = data.setdefault("apis", {})
        if str(apis.get(key, "")) == str(value):
            return
        apis[key] = value
        tmp_path: str = path + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=4, ensure_ascii=False)
        os.replace(tmp_path, path)
        logger.info(f"⚙️ settings.json actualizado: {key}={value}")
    except Exception as e:
        logger.debug(f"No se pudo actualizar {key} en settings.json: {e}")

def get_notif_state_path() -> str:
    return os.path.join(get_config_dir(), "doorbell_notif_state.json")

def load_seen_notifications() -> Dict[str, int]:
    """Carga los IDs de notificaciones ya vistas (persistencia entre reinicios)."""
    try:
        with open(get_notif_state_path(), "r", encoding="utf-8") as f:
            data: Any = json.load(f)
        seen: Any = data.get("seen", {}) if isinstance(data, dict) else {}
        if not isinstance(seen, dict):
            return {}
        now: int = int(time.time())
        out: Dict[str, int] = {}
        for notif_id, post_time in seen.items():
            try:
                pt: int = int(post_time)
            except (TypeError, ValueError):
                continue
            # postTime=0: Tuya no siempre lo publica; se conserva como "visto"
            # hasta que el monitor pode los IDs que ya no están activos.
            if pt == 0:
                out[str(notif_id)] = 0
                continue
            if (now - (pt // 1000)) <= NOTIF_STATE_MAX_AGE:
                out[str(notif_id)] = pt
        return out
    except Exception:
        return {}

def save_seen_notifications(seen: Dict[str, int]) -> None:
    """Persiste los últimos IDs vistos, acotado para no crecer indefinidamente."""
    try:
        items: List[Tuple[str, int]] = sorted(seen.items(), key=lambda kv: kv[1], reverse=True)[:NOTIF_STATE_MAX_ITEMS]
        os.makedirs(get_config_dir(), exist_ok=True)
        with open(get_notif_state_path(), "w", encoding="utf-8") as f:
            json.dump({"seen": dict(items), "updated": int(time.time())}, f)
    except Exception as e:
        logger.debug(f"No se pudo guardar el estado de notificaciones: {e}")

def find_project_root() -> Optional[str]:
    """Busca la raíz del proyecto basándose en package.json"""
    curr = Path(__file__).resolve().parent
    for _ in range(5):
        if (curr / "package.json").exists() or (curr / "src" / "App.vue").exists():
            return str(curr)
        curr = curr.parent
    return None

def find_script(script_rel_path: str) -> Optional[str]:
    """Busca un script en varias ubicaciones posibles del sistema"""
    script_dir = os.path.dirname(os.path.abspath(__file__))
    proj_root = find_project_root()
    user_home = str(Path.home())
    
    posibles = [
        os.path.join(script_dir, script_rel_path),
        os.path.join(script_dir, "../../..", script_rel_path),
        os.path.join(user_home, "Descargas/Fina-Ergen", script_rel_path),
        os.path.join("/usr/lib/fina-ergen/_up_", script_rel_path),
        os.path.join("/usr/lib/fina-ergen", script_rel_path),
        os.path.join(os.getcwd(), script_rel_path)
    ]
    for p in posibles:
        if p and os.path.exists(p):
            return p
    return None

def load_doorbell_config() -> Tuple[str, bool]:
    """Carga la configuración del timbre desde settings.json"""
    config_dir: str = get_config_dir()
    proj_root: Optional[str] = find_project_root()
    doorbell_ip: str = ""
    configured: bool = False

    paths: List[str] = [
        os.path.join(config_dir, "settings.json"),
        os.path.join(str(proj_root), "config", "settings.json") if proj_root else ""
    ]
    
    for p in paths:
        if p and os.path.exists(p):
            try:
                with open(p, "r", encoding="utf-8") as f:
                    data: Dict[str, Any] = json.load(f)
                    # 1. Mirar en APIS
                    timeout_ip = data.get("apis", {}).get("TIMBRE_IP")
                    if timeout_ip:
                        doorbell_ip = str(timeout_ip)
                        configured = True
                    
                    # 2. Mirar en Devices
                    devices: Any = data.get("devices", [])
                    if isinstance(devices, list):
                        for d in devices:
                            d_type: str = str(d.get("type", "")).lower()
                            d_name: str = str(d.get("name", "")).lower()
                            if any(x in d_type or x in d_name for x in ["timbre", "doorbell", "tuya"]):
                                doorbell_ip = str(d.get("ip", doorbell_ip))
                                configured = True
                                break
            except Exception:
                pass
    return doorbell_ip, configured

def adb_device_ready(target: str, attempts: int = 3) -> bool:
    """True si `target` figura como 'device' (nunca 'offline').

    Reintenta unas veces para no confundir un parpadeo de ADB con una caída.
    """
    for i in range(attempts):
        try:
            res = subprocess.run(["adb", "devices"], capture_output=True, text=True, timeout=3) # type: ignore
            for line in res.stdout.splitlines():
                if line.startswith(target) and "\tdevice" in line:
                    return True
        except Exception:
            pass
        if i < attempts - 1:
            time.sleep(2)
    return False


def adb_state(target: str) -> str:
    """Estado ADB del target: 'device', 'offline', 'unauthorized' o ''."""
    try:
        res = subprocess.run(["adb", "devices"], capture_output=True, text=True, timeout=3) # type: ignore
        for line in res.stdout.splitlines():
            if line.startswith(target):
                parts = line.split()
                return parts[1] if len(parts) > 1 else ""
    except Exception:
        pass
    return ""


def reconnect_adb(target: str = "") -> bool:
    """Reconexión limpia de ADB y verificación real de arranque de Android.

    Solo hace `disconnect` si el dispositivo quedó en estado 'offline'; si está
    sano, un `connect` idempotente alcanza (evita falsos positivos).
    """
    tgt: str = target or WAYDROID_ADB_DEFAULT
    try:
        if adb_state(tgt) == "offline":
            subprocess.run(["adb", "disconnect", tgt], capture_output=True, timeout=5) # type: ignore
        subprocess.run(["adb", "connect", tgt], capture_output=True, timeout=5) # type: ignore
        if not adb_device_ready(tgt):
            return False
        probe = subprocess.run(
            ["adb", "-s", tgt, "shell", "getprop", "sys.boot_completed"],
            capture_output=True, text=True, timeout=4,
        ) # type: ignore
        return probe.returncode == 0 and "1" in probe.stdout
    except Exception:
        return False


def wait_for_adb(target: str, timeout: int = 180) -> bool:
    """Espera a que Android arranque y ADB quede en estado 'device' (no 'offline').

    El arranque en frío de Waydroid puede tardar más de un minuto; por eso el
    timeout es amplio y se registra el progreso para no parecer colgado.
    """
    start: float = time.time()
    last_log: float = 0.0
    while time.time() - start < timeout:
        try:
            subprocess.run(["adb", "connect", target], capture_output=True, timeout=5) # type: ignore
            if adb_device_ready(target):
                probe = subprocess.run(
                    ["adb", "-s", target, "shell", "getprop", "sys.boot_completed"],
                    capture_output=True, text=True, timeout=4,
                ) # type: ignore
                if probe.returncode == 0 and "1" in probe.stdout:
                    return True
        except Exception:
            pass
        if time.time() - last_log >= 15:
            last_log = time.time()
            logger.info(f"⏳ Esperando arranque de Android/ADB... ({int(time.time() - start)}s/{timeout}s)")
        time.sleep(2)
    return False

def setup_virtual_audio() -> None:
    """Configura el sink virtual para aislamiento de audio"""
    try:
        # 1. Sink Virtual
        check_sink = subprocess.run(f"pactl list short sinks | grep {VIRTUAL_SINK_NAME}", shell=True, capture_output=True)
        if check_sink.returncode != 0:
            logger.info("🎛️ Creando Sink Virtual Ergen...")
            subprocess.run(["pactl", "load-module", "module-null-sink", f"sink_name={VIRTUAL_SINK_NAME}", f"sink_properties=device.description=Fina_Virtual_Mic"], capture_output=True) # type: ignore

        # 2. Loopback
        check_loop = subprocess.run(f"pactl list short modules | grep module-loopback | grep {VIRTUAL_SINK_NAME}.monitor", shell=True, capture_output=True)
        if check_loop.returncode != 0:
            logger.info("🎛️ Creando Loopback Virtual...")
            subprocess.run(["pactl", "load-module", "module-loopback", f"source={VIRTUAL_SINK_NAME}.monitor"], capture_output=True) # type: ignore
            
    except Exception as e:
        logger.error(f"⚠️ Error setup audio: {e}")

def is_device_online(ip: str) -> bool:
    """Verifica conectividad IP rápida"""
    if not ip: return False
    try:
        res = subprocess.run(["ping", "-c", "1", "-W", "1", ip], capture_output=True, timeout=2) # type: ignore
        return res.returncode == 0
    except Exception:
        return False

def get_local_ip() -> Optional[str]:
    """Detecta la IP local de la interfaz activa."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(0.5)
        s.connect(("8.8.8.8", 80))
        local_ip: str = s.getsockname()[0]
        s.close()
        if local_ip and not local_ip.startswith("127."):
            return local_ip
    except Exception:
        pass
    try:
        res = subprocess.run(["ip", "route", "get", "1"], capture_output=True, text=True, timeout=1)
        match = re.search(r"src\s+([\d\.]+)", res.stdout)
        if match:
            return match.group(1)
    except Exception:
        pass
    return None

def get_arp_entry(ip: str) -> Optional[str]:
    """Devuelve la MAC asociada a una IP según la tabla ARP (sin escanear)."""
    if not ip:
        return None
    try:
        res = subprocess.run(["ip", "neigh", "show", ip], capture_output=True, text=True, timeout=2)
        match = re.search(r"lladdr\s+([0-9a-fA-F:]{17})", res.stdout)
        return match.group(1).upper() if match else None
    except Exception:
        return None

def find_ip_by_mac(mac: str) -> Optional[str]:
    """Busca una MAC en la tabla ARP local (rápido, sin tráfico de red)."""
    if not mac:
        return None
    target: str = mac.upper()
    try:
        res = subprocess.run(["ip", "neigh"], capture_output=True, text=True, timeout=2)
        for line in res.stdout.splitlines():
            if target in line.upper():
                parts: List[str] = line.split()
                if parts:
                    return parts[0]
    except Exception:
        pass
    return None

def scan_ip_by_mac(mac: str) -> Optional[str]:
    """Ping sweep /24 bajo demanda para poblar ARP y localizar la MAC estable."""
    if not mac:
        return None
    local_ip: Optional[str] = get_local_ip()
    if not local_ip:
        return None
    subnet: str = ".".join(local_ip.split(".")[:3])

    def ping_host(host: str) -> str:
        try:
            subprocess.run(
                ["ping", "-c", "1", "-W", "1", host],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=2,
            )
            return host
        except Exception:
            return ""

    try:
        with ThreadPoolExecutor(max_workers=50) as executor:
            list(executor.map(ping_host, [f"{subnet}.{i}" for i in range(1, 255)]))
    except Exception:
        pass
    return find_ip_by_mac(mac)

def speak_local(text: str) -> None:
    """Feedback de voz local usando utils.py del proyecto o sistema"""
    logger.info(f"🗣️ Notificación: {text}")
    try:
        utils_path = find_script("utils.py")
        if utils_path:
            subprocess.Popen(
                [sys.executable, utils_path, "speak", text],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            return
    except Exception as e:
        logger.warning(f"No se pudo invocar utils.py speak: {e}")
    print(f"(LOG) {text}")

# ---------------------------------------------------------------------------
# UI Automator: encontrar/tocar nodos por nombre (resource-id / texto / desc)
# ---------------------------------------------------------------------------

def adb(args: List[str], timeout: float = 5.0) -> subprocess.CompletedProcess:
    """Ejecuta un comando ADB sobre Waydroid devolviendo texto."""
    return subprocess.run(
        ["adb", "-s", WAYDROID_ADB_DEFAULT, *args],
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _norm(value: str) -> str:
    """Normaliza texto para comparar sin depender de acentos/mayúsculas."""
    if not value:
        return ""
    decomposed: str = unicodedata.normalize("NFKD", value)
    ascii_text: str = decomposed.encode("ascii", "ignore").decode("ascii")
    return re.sub(r"\s+", " ", ascii_text).strip().lower()


def ensure_screen_awake() -> None:
    """Despierta y mantiene encendida la pantalla de Android (sin coordenadas)."""
    try:
        adb(["shell", "input", "keyevent", "KEYCODE_WAKEUP"], timeout=3)
        adb(["shell", "wm", "dismiss-keyguard"], timeout=3)
        adb(["shell", "svc", "power", "stayon", "true"], timeout=3)
    except Exception as e:
        logger.debug(f"No se pudo despertar la pantalla: {e}")


def ensure_tuya_running() -> None:
    """Relanza Tuya si no está corriendo (stopped=true => sin push)."""
    try:
        res = adb(["shell", "pidof", "com.tuya.smart"], timeout=4)
        if res.returncode == 0 and (res.stdout or "").strip():
            return
        logger.info("📱 Tuya no está corriendo; relanzando para recibir push...")
        get_waydroid_ip()
        adb(["shell", "am", "start", "-n", "com.tuya.smart/com.smart.ThingSplashActivity"], timeout=6)
        time.sleep(4)
        adb(["shell", "input", "keyevent", "KEYCODE_HOME"], timeout=4)
    except Exception:
        pass


def expand_notifications() -> None:
    """Abre el panel de notificaciones (más fiable que las heads-up)."""
    try:
        adb(["shell", "cmd", "statusbar", "expand-notifications"], timeout=3)
    except Exception:
        pass


def collapse_notifications() -> None:
    """Cierra el panel de notificaciones."""
    try:
        adb(["shell", "cmd", "statusbar", "collapse"], timeout=3)
    except Exception:
        pass


def ui_dump(timeout: float = 6.0) -> Optional[str]:
    """Volca la jerarquía de UI con UI Automator y devuelve el XML.

    Reintenta con `--compressed` (la animación de la notificación puede romper
    el primer intento). Devuelve None si no fue posible.
    """
    for attempt in range(2):
        try:
            args: List[str] = ["shell", "uiautomator", "dump"]
            if attempt == 1:
                args.append("--compressed")
            args.append(UI_DUMP_TMP)
            res = adb(args, timeout=timeout)
            if "dumped to" not in (res.stdout + res.stderr).lower() and res.returncode != 0:
                continue
            read = adb(["shell", "cat", UI_DUMP_TMP], timeout=timeout)
            xml: str = (read.stdout or "").strip()
            if xml.startswith("<") and "<hierarchy" in xml:
                return xml
        except Exception:
            pass
        time.sleep(0.4)
    return None


def parse_nodes(xml: str) -> List[Dict[str, Any]]:
    """Convierte el XML de UI Automator en una lista de nodos con área válida."""
    nodes: List[Dict[str, Any]] = []
    if not xml:
        return nodes
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        return nodes
    for elem in root.iter("node"):
        bounds: str = elem.attrib.get("bounds", "")
        match = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", bounds)
        if not match:
            continue
        x1, y1, x2, y2 = (int(v) for v in match.groups())
        if x2 <= x1 or y2 <= y1:
            continue
        nodes.append({
            "id": elem.attrib.get("resource-id", "") or "",
            "text": elem.attrib.get("text", "") or "",
            "desc": elem.attrib.get("content-desc", "") or "",
            "class": elem.attrib.get("class", "") or "",
            "package": elem.attrib.get("package", "") or "",
            "bounds": bounds,
            "rect": (x1, y1, x2, y2),
        })
    return nodes


def node_center(node: Dict[str, Any]) -> Tuple[int, int]:
    x1, y1, x2, y2 = node["rect"]
    return ((x1 + x2) // 2, (y1 + y2) // 2)


def find_node(
    xml: str, selectors: Tuple[List[str], List[str], List[str]]
) -> Optional[Dict[str, Any]]:
    """Busca un nodo por resource-id, content-desc o texto visible.

    Prioriza resource-id (estable entre idiomas) y luego etiquetas visibles.
    """
    ids, texts, descs = selectors
    nodes: List[Dict[str, Any]] = parse_nodes(xml)

    if ids:
        for node in nodes:
            rid: str = node["id"]
            if rid and any(sel in rid for sel in ids):
                return node
    if descs:
        for node in nodes:
            label: str = _norm(node["text"] + " " + node["desc"])
            if any(_norm(sel) in label for sel in descs):
                return node
    if texts:
        for node in nodes:
            label = _norm(node["text"] + " " + node["desc"])
            if any(_norm(sel) in label for sel in texts):
                return node
    return None


def tap_node(node: Dict[str, Any]) -> None:
    x, y = node_center(node)
    logger.info(
        f"[UI] Tocado nodo id={node['id'] or '—'} texto={node['text']!r} "
        f"bounds={node['bounds']} → ({x},{y})"
    )
    try:
        adb(["shell", "input", "tap", str(x), str(y)], timeout=4)
    except Exception as e:
        logger.warning(f"[UI] Falló el tap en ({x},{y}): {e}")


def tap_screen(rx: float, ry: float) -> None:
    """Toca una posición relativa (0..1) de la pantalla."""
    width, height = screen_size()
    try:
        adb(["shell", "input", "tap", str(int(width * rx)), str(int(height * ry))], timeout=4)
    except Exception:
        pass


def screen_size() -> Tuple[int, int]:
    try:
        res = adb(["shell", "wm", "size"], timeout=3)
        match = re.search(r"(\d+)x(\d+)", res.stdout or "")
        if match:
            return int(match.group(1)), int(match.group(2))
    except Exception:
        pass
    return (450, 820)


def focused_activity() -> str:
    try:
        res = adb(["shell", "dumpsys", "window", "windows"], timeout=4)
        match = re.search(r"mCurrentFocus=(\S+)", res.stdout or "")
        return match.group(1) if match else ""
    except Exception:
        return ""


def save_ui_diagnostics(tag: str, xml: Optional[str], extra: str = "") -> Optional[str]:
    """Guarda dump + ventana activa para ajustar selectores con datos reales."""
    try:
        day: str = time.strftime("%Y-%m-%d")
        folder: str = os.path.join(
            str(Path.home()), ".config", "Fina", "Logs", day,
            f"doorbell_ui_{time.strftime('%H-%M-%S')}_{tag}",
        )
        os.makedirs(folder, exist_ok=True)
        if xml:
            with open(os.path.join(folder, "ui.xml"), "w", encoding="utf-8") as f:
                f.write(xml)
        with open(os.path.join(folder, "contexto.txt"), "w", encoding="utf-8") as f:
            f.write(f"tag={tag}\nfocus={focused_activity()}\n{extra}\n")
        logger.info(f"[UI] Diagnóstico guardado en {folder}")
        return folder
    except Exception as e:
        logger.debug(f"No se pudo guardar el diagnóstico UI: {e}")
        return None


def wait_for_node(
    selectors: Tuple[List[str], List[str], List[str]],
    timeout: float = 12.0,
    interval: float = 1.0,
) -> Optional[Dict[str, Any]]:
    """Espera hasta que aparezca un nodo (p. ej. el PTT tras conectar)."""
    deadline: float = time.time() + timeout
    while time.time() < deadline:
        xml: Optional[str] = ui_dump()
        if xml:
            node: Optional[Dict[str, Any]] = find_node(xml, selectors)
            if node:
                return node
        time.sleep(interval)
    return None


def answer_doorbell() -> bool:
    """Atiende la llamada tocando el nodo 'Atender' (con fallbacks)."""
    ensure_screen_awake()

    # 1) Intento directo sobre la ventana activa / heads-up.
    xml: Optional[str] = ui_dump()
    if xml:
        node: Optional[Dict[str, Any]] = find_node(xml, ANSWER_SELECTORS)
        if node:
            logger.info("[UI] Nodo 'Atender' encontrado en la ventana activa.")
            save_ui_diagnostics("answer_ok", xml, f"id={node['id']} bounds={node['bounds']}")
            tap_node(node)
            return True

    # 2) Panel de notificaciones (más estable que las heads-up).
    logger.info("[UI] 'Atender' no visible; abriendo panel de notificaciones...")
    expand_notifications()
    time.sleep(1.5)
    xml = ui_dump()
    if xml:
        node = find_node(xml, ANSWER_SELECTORS)
        if node:
            logger.info("[UI] Nodo 'Atender' encontrado en el panel de notificaciones.")
            save_ui_diagnostics("answer_ok_shade", xml, f"id={node['id']} bounds={node['bounds']}")
            tap_node(node)
            time.sleep(0.5)
            collapse_notifications()
            return True

        # 2b) Fallback: tocar la esquina inferior derecha de la fila del timbre.
        row: Optional[Dict[str, Any]] = find_node(xml, RING_ROW_SELECTORS)
        if row:
            x1, y1, x2, y2 = row["rect"]
            tx: int = x2 - max(20, (x2 - x1) // 6)
            ty: int = (y1 + y2) // 2
            logger.warning(f"[UI] Fila de timbre encontrada; tap de respaldo en ({tx},{ty}).")
            save_ui_diagnostics("answer_row_fallback", xml, f"tap=({tx},{ty})")
            try:
                adb(["shell", "input", "tap", str(tx), str(ty)], timeout=4)
            except Exception:
                pass
            time.sleep(0.5)
            collapse_notifications()
            return True

    save_ui_diagnostics("answer_failed", xml, "No se encontró el nodo 'Atender'.")
    collapse_notifications()

    # 3) Último recurso: proporción histórica (72%/19%) con aviso.
    logger.warning("[UI] Sin nodo 'Atender'; usando coordenada de respaldo 72%/19%.")
    tap_screen(0.72, 0.19)
    return False


def start_press(node: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Inicia un press-and-hold determinista sobre el nodo (PTT)."""
    x, y = node_center(node)
    try:
        res = adb(["shell", "input", "motionevent", "DOWN", str(x), str(y)], timeout=4)
        if res.returncode == 0:
            logger.info(f"[UI] PTT presionado (motionevent DOWN) en ({x},{y}).")
            return {"mode": "motionevent", "x": x, "y": y}
    except Exception:
        pass
    logger.warning("[UI] input motionevent no disponible; usando swipe largo en segundo plano.")
    try:
        proc = subprocess.Popen([
            "adb", "-s", WAYDROID_ADB_DEFAULT, "shell", "input", "swipe",
            str(x), str(y), str(x), str(y), "15000",
        ])
        return {"mode": "swipe", "proc": proc, "x": x, "y": y}
    except Exception as e:
        logger.error(f"[UI] No se pudo iniciar el PTT: {e}")
        return None


def end_press(token: Optional[Dict[str, Any]]) -> None:
    """Suelta el PTT iniciado con `start_press`."""
    if not token:
        return
    x, y = token.get("x", 0), token.get("y", 0)
    try:
        if token.get("mode") == "motionevent":
            adb(["shell", "input", "motionevent", "UP", str(x), str(y)], timeout=4)
        else:
            proc = token.get("proc")
            if proc and proc.poll() is None:
                proc.terminate()
            # Limpieza: si el swipe dejó el DOWN pegado, forzamos el UP.
            try:
                adb(["shell", "input", "motionevent", "UP", str(x), str(y)], timeout=3)
            except Exception:
                pass
    except Exception as e:
        logger.debug(f"[UI] Error soltando el PTT: {e}")
    logger.info("[UI] PTT soltado.")


def hang_up_doorbell() -> bool:
    """Cuelga la llamada tocando el nodo 'Colgar' (con fallbacks)."""
    ensure_screen_awake()

    xml: Optional[str] = None
    # 1) Pantalla de llamada: tv_doorbell_close vive ahí, pero los controles
    #    se ocultan solos tras unos segundos -> revelar y reintentar el dump.
    for attempt in range(4):
        xml = ui_dump()
        if xml:
            node: Optional[Dict[str, Any]] = find_node(xml, HANGUP_SELECTORS)
            if node:
                logger.info(f"[UI] Nodo 'Colgar' encontrado (id={node['id'] or '—'}).")
                tap_node(node)
                return True
        if attempt < 2:
            logger.info("[UI] Controles ocultos; tocando el centro para mostrarlos...")
            tap_screen(0.5, 0.5)
            time.sleep(1.2)

    # 2) Solo si NO estamos en la pantalla de llamada, buscar en notificaciones.
    in_call: bool = bool(xml) and (
        "tv_doorbell_close" in (xml or "")
        or "camera_video_view" in (xml or "")
        or "fl_accept" in (xml or "")
    )
    if not in_call:
        logger.info("[UI] 'Colgar' no visible; abriendo panel de notificaciones...")
        expand_notifications()
        time.sleep(1.5)
        xml = ui_dump()
        if xml:
            node = find_node(xml, HANGUP_SELECTORS)
            if node:
                logger.info("[UI] Nodo 'Colgar' encontrado en el panel de notificaciones.")
                tap_node(node)
                time.sleep(0.5)
                collapse_notifications()
                return True

    save_ui_diagnostics("hangup_failed", xml, "No se encontró el nodo 'Colgar'.")
    collapse_notifications()

    # 3) Respaldo proporcional (sin píxeles fijos): centro relativo de
    #    tv_doorbell_close [76,705][148,777] sobre 450x820 -> (0.25, 0.90).
    logger.warning("[UI] Sin nodo 'Colgar'; tap de respaldo proporcional (0.25, 0.90).")
    tap_screen(0.25, 0.90)
    return False


def cleanup_tuya() -> None:
    """Sale de la llamada SIN force-stop.

    Un `am force-stop` deja el paquete en stopped=true: Android no entrega
    push a apps detenidas y el próximo timbre nunca llega a Waydroid
    (confirmado en vivo: timbre de las 14:51 sin notificación). Solo HOME/BACK.
    """
    try:
        collapse_notifications()
        adb(["shell", "input", "keyevent", "KEYCODE_HOME"], timeout=4)
        time.sleep(0.5)
        if "tuya" in focused_activity().lower():
            adb(["shell", "input", "keyevent", "KEYCODE_BACK"], timeout=4)
            adb(["shell", "input", "keyevent", "KEYCODE_HOME"], timeout=4)
    except Exception:
        pass


def ring_answer_flow() -> None:
    """Flujo completo por nodos: atender → PTT + voz → colgar."""
    answered: bool = answer_doorbell()

    ptt_node: Optional[Dict[str, Any]] = wait_for_node(PTT_SELECTORS, timeout=12 if answered else 6)
    token: Optional[Dict[str, Any]] = None
    if ptt_node:
        logger.info(f"[UI] PTT encontrado: id={ptt_node['id'] or '—'} bounds={ptt_node['bounds']}")
        token = start_press(ptt_node)
        time.sleep(1.5)  # margen para que Android abra el micrófono
        route_virtual_mic()
    if not token:
        # La barra de llamada se oculta sola: revelarla y reintentar la búsqueda.
        tap_screen(0.5, 0.5)
        time.sleep(1.0)
        ptt_node = wait_for_node(PTT_SELECTORS, timeout=5)
        if ptt_node:
            logger.info(f"[UI] PTT encontrado tras revelar controles: id={ptt_node['id'] or '—'} bounds={ptt_node['bounds']}")
            token = start_press(ptt_node)
            time.sleep(1.5)  # margen para que Android abra el micrófono
            route_virtual_mic()
    if not token:
        # Respaldo físico de esta versión de Tuya (sin nodo de micrófono):
        # mantener presionada la zona fl_accept [225,711][450,771] -> (337,741).
        save_ui_diagnostics("ptt_failed", ui_dump(), "No se encontró el nodo del PTT.")
        fb_node: Dict[str, Any] = {
            "id": "com.tuya.smart:id/fl_accept (respaldo)",
            "text": "", "desc": "", "class": "", "package": "com.tuya.smart",
            "bounds": "[225,711][450,771]", "rect": (225, 711, 450, 771),
        }
        logger.warning("[UI] Sin nodo PTT; press-hold de respaldo en fl_accept (337,741).")
        token = start_press(fb_node)
        time.sleep(1.5)  # margen para que Android abra el micrófono
        route_virtual_mic()

    h: int = int(time.strftime("%H"))
    saludo: str = "buenos días" if 6 <= h < 12 else "buenas tardes" if 12 <= h < 20 else "buenas noches"
    mensaje: str = f"{saludo}. En unos segundos serás atendido. Gracias."

    logger.info(f"🗣️ Fina: '{mensaje}'")
    api_notify("state", {"status": "speaking", "process": mensaje})

    os.environ["PULSE_SINK"] = VIRTUAL_SINK_NAME
    try:
        speak_local(mensaje)
    except Exception:
        pass
    finally:
        os.environ.pop("PULSE_SINK", None)

    time.sleep(1.0)
    end_press(token)

    logger.info("⏳ Esperando 20s para estabilizar y luego colgar...")
    time.sleep(20)

    logger.info("🔴 Finalizando llamada...")
    hang_up_doorbell()

    logger.info("🧹 Limpiando Waydroid (Kill App + Home)...")
    time.sleep(1)
    cleanup_tuya()

    logger.info("📡 Notificando colgado a la interfaz...")
    api_notify("command", {"name": "doorbell-hangup", "payload": {}})
    print(json.dumps({"type": "event", "name": "doorbell-hangup", "payload": {}}), flush=True)
    logger.info("✅ Ciclo de timbre completado exitosamente.")


def route_virtual_mic() -> None:
    """Enruta la captura de audio de Waydroid al monitor del sink virtual."""
    try:
        virtual_source: str = subprocess.check_output(
            "LC_ALL=C pactl list short sources | grep 'FinaVoice.monitor' | cut -f1",
            shell=True,
        ).decode().strip()
        output: str = subprocess.check_output(
            "LC_ALL=C pactl list source-outputs", shell=True
        ).decode()
        waydroid_id: Optional[str] = None
        if "Waydroid" in output:
            for block in re.split(r"(?:Source Output|Salida de fuente) #", output):
                if "Waydroid" in block:
                    waydroid_id = block.split("\n")[0].strip()
                    break
        if waydroid_id and virtual_source:
            subprocess.run(
                f"pactl move-source-output {waydroid_id} {virtual_source}",
                shell=True,
                capture_output=True,
            )
    except Exception:
        pass


def ui_probe() -> None:
    """Modo diagnóstico: lista los nodos visibles sin tocar el timbre."""
    logger.info("🧪 [UI-PROBE] Volcando la jerarquía de UI actual...")
    get_waydroid_ip()
    try:
        subprocess.run(["adb", "connect", WAYDROID_ADB_DEFAULT], capture_output=True, timeout=5) # type: ignore
    except Exception:
        pass
    ensure_screen_awake()
    xml: Optional[str] = ui_dump(timeout=8)
    if not xml:
        logger.error("❌ No se pudo obtener el dump (¿Waydroid corriendo?).")
        sys.exit(1)

    nodes: List[Dict[str, Any]] = parse_nodes(xml)
    for node in nodes:
        if not (node["id"] or node["text"] or node["desc"]):
            continue
        print(
            f"[UI] id={node['id'] or '—'} text={node['text']!r} "
            f"desc={node['desc']!r} bounds={node['bounds']} class={node['class']}"
        )
    folder: Optional[str] = save_ui_diagnostics("probe", xml, f"nodos={len(nodes)}")
    logger.info(f"🧪 [UI-PROBE] {len(nodes)} nodos. Dump en {folder}")
    sys.exit(0)


def ensure_infrastructure() -> bool:
    """Asegura que Waydroid y Weston estén operativos de forma robusta"""
    get_waydroid_ip() # Refrescamos IP por si cambió o se activó tarde
    try:
        # 1. Chequeo de proceso vivo
        check_weston = subprocess.run("pgrep -f '[w]eston.*config'", shell=True, capture_output=True)
        
        # 2. Salud real de ADB (con reconexión limpia antes de declararlo muerto)
        adb_alive = reconnect_adb()

        if check_weston.returncode != 0 or not adb_alive:
            if check_weston.returncode == 0 and not adb_alive:
                logger.warning("👻 Weston vivo pero ADB muerto (fantasma). Reiniciando...")
            else:
                logger.info("🚀 [INFRA] No se detectó Weston activo. Iniciando sistema Android...")
            
            # Limpieza proactiva
            subprocess.run("waydroid session stop", shell=True, capture_output=True, timeout=5)
            subprocess.run("pkill -9 -f weston", shell=True, capture_output=True)
            
            script_path: Optional[str] = find_script("scripts/start_hidden_system.sh")
            if not script_path:
                logger.error("❌ No se encontró script de arranque.")
                return False

            env = os.environ.copy()
            env["DISPLAY"] = ":0"
            proj_root = find_project_root()
            _log_dir = os.path.join(str(Path.home()), ".config", "Fina", "Logs")
            try:
                os.makedirs(_log_dir, exist_ok=True)
                _script_log = open(os.path.join(_log_dir, f"start_hidden_{time.strftime('%H-%M-%S')}.log"), "a", encoding="utf-8")
            except Exception:
                _script_log = subprocess.DEVNULL  # type: ignore
            subprocess.Popen(
                ["bash", script_path],
                env=env,
                stdout=_script_log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                cwd=proj_root
            )
            logger.info("🏗️ Script de arranque lanzado (log en ~/.config/Fina/Logs/start_hidden_*.log).")
            
            if not wait_for_adb(WAYDROID_ADB_DEFAULT, timeout=240):
                logger.error("❌ Error: Waydroid no respondió tras 240s.")
                return False

            get_waydroid_ip()  # Ya arrancado: refrescamos la IP real
            time.sleep(3)
            # Desbloqueo y pre-calentamiento (sin coordenadas: headless).
            ensure_screen_awake()
            subprocess.run(["adb", "-s", WAYDROID_ADB_DEFAULT, "shell", "am", "start", "-n", "com.tuya.smart/com.smart.ThingSplashActivity"], capture_output=True) # type: ignore
            time.sleep(5)
            subprocess.run(["adb", "-s", WAYDROID_ADB_DEFAULT, "shell", "input", "keyevent", "3"], capture_output=True) # type: ignore

            # Lanzar Streamer (solo si el puerto 8555 está libre)
            streamer_p: Optional[str] = find_script("streamer.py")
            if streamer_p:
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as _s:
                    _s.settimeout(0.2)
                    _port_busy: bool = _s.connect_ex(('127.0.0.1', 8555)) == 0
                if not _port_busy:
                    try:
                        _slog = open(os.path.join(_log_dir, "streamer.log"), "a", encoding="utf-8")
                    except Exception:
                        _slog = subprocess.DEVNULL  # type: ignore
                    subprocess.Popen(
                        [sys.executable, streamer_p],
                        stdout=_slog,
                        stderr=subprocess.STDOUT,
                        start_new_session=True,
                    )
        else:
            # Si ya está vivo, solo aseguramos pantalla despierta y encendida.
            logger.info("✅ Infraestructura detectada activa. Asegurando pantalla despierta...")
            ensure_screen_awake()
            ensure_tuya_running()
            
        return True
    except Exception as e:
        logger.error(f"⚠️ Error infraestructura: {e}")
        return False

def api_notify(endpoint: str, data: Dict[str, Any]) -> None:
    """Envía comandos a la API local de Fina"""
    try:
        url: str = f"http://127.0.0.1:18000/api/{endpoint}"
        req = urllib.request.Request(url, data=json.dumps(data).encode(), headers={'Content-Type': 'application/json'}, method='POST')
        with urllib.request.urlopen(req, timeout=0.5) as _:
            pass
    except Exception:
        pass


def read_notification_dump() -> str:
    """Lee el volcado de notificaciones de Android vía ADB."""
    try:
        res = subprocess.run(
            ["adb", "-s", WAYDROID_ADB_DEFAULT, "shell", "dumpsys", "notification", "--noredact"],
            capture_output=True, text=True, timeout=3
        )
        if res.returncode != 0:
            return ""
        return res.stdout or ""
    except Exception:
        return ""

def visible_notification_text(block: str) -> str:
    """Extrae solo el texto visible (título/mensaje), evitando canales y metadatos."""
    values: List[str] = re.findall(
        r"(?:android\.title|android\.text|tickerText)=(.*?)(?:\n|$)", block
    )
    return " ".join(values).strip().lower()

def is_service_notification(block: str) -> bool:
    """Descarta notificaciones persistentes/de servicio (ONGOING/FOREGROUND)."""
    match = re.search(r"flags=0x([0-9a-fA-F]+)", block)
    if not match:
        return False
    try:
        flags: int = int(match.group(1), 16)
    except ValueError:
        return False
    # FLAG_ONGOING_EVENT (0x2) | FLAG_FOREGROUND_SERVICE (0x40)
    return bool(flags & 0x2 or flags & 0x40)

def notification_timestamp(block: str) -> int:
    """Obtiene una marca temporal (ms) de la notificación.

    Tuya no siempre publica `postTime` (a veces `postTime=0`), lo que hacía que
    un toque real se descartara. Se prueban otros campos del volcado antes de
    darlo por desconocido.
    """
    for field in NOTIF_TIME_FIELDS:
        match = re.search(rf"\b{field}=(\d+)", block)
        if not match:
            continue
        try:
            value: int = int(match.group(1))
        except ValueError:
            continue
        if value <= 0:
            continue
        # Valores en segundos se convierten a milisegundos.
        return value if value > 1_000_000_000_000 else value * 1000
    return 0

def list_ring_notifications(raw: str) -> Dict[str, Tuple[int, str]]:
    """Devuelve {id: (timestamp_ms, texto)} de notificaciones de timbre activas."""
    if not raw:
        return {}
    # La sección de archivo contiene notificaciones viejas ya descartadas.
    cut_points: List[int] = [
        idx for idx in (
            raw.find("Archive (old notifications)"),
            raw.find("mArchive"),
        ) if idx != -1
    ]
    active: str = raw[:min(cut_points)] if cut_points else raw

    found: Dict[str, Tuple[int, str]] = {}
    for block in active.split("NotificationRecord("):
        if "com.tuya.smart" not in block:
            continue
        if is_service_notification(block):
            continue
        text: str = visible_notification_text(block)
        if any(keyword in text for keyword in IGNORE_KEYWORDS):
            continue
        if not any(keyword in text for keyword in RING_KEYWORDS):
            continue
        key_match = re.search(r"key=([^\s\)]+)", block)
        post_time: int = notification_timestamp(block)
        key: str = key_match.group(1) if key_match else "tuya"
        if post_time:
            notif_id: str = f"{key}:{post_time}"
        else:
            # Sin reloj fiable: la clave sola identifica la notificación
            # (la novedad respecto de la línea base es la que dispara).
            notif_id = f"{key}:sinhora"
        found[notif_id] = (post_time, text.strip())
    return found

def check_tuya_ring_notification(
    seen: Dict[str, int], baseline_ready: bool
) -> Tuple[bool, Dict[str, int], bool, str]:
    """Detecta un toque nuevo de Tuya evitando notificaciones previas o de servicio.

    La primera lectura válida se usa como línea base (nunca dispara). Después,
    una notificación nueva y fresca se considera un toque real. Si Tuya no
    publica una hora (`postTime=0`), el simple hecho de ser nueva dispara.
    Los IDs que dejan de estar activos se podan para permitir re-timbrar con la
    misma clave.
    """
    raw: str = read_notification_dump()
    if not raw:
        return False, seen, baseline_ready, ""

    found: Dict[str, Tuple[int, str]] = list_ring_notifications(raw)
    now_ms: int = int(time.time() * 1000)

    if not baseline_ready:
        initial_len: int = len(seen)
        for notif_id, (post_time, _) in found.items():
            seen.setdefault(notif_id, post_time)
        if len(seen) != initial_len:
            save_seen_notifications(seen)
        logger.info(f"🧭 Línea base de notificaciones Tuya establecida ({len(found)} activas)")
        return False, seen, True, ""

    ring: bool = False
    matched_text: str = ""
    for notif_id, (post_time, notif_text) in found.items():
        if notif_id in seen:
            continue
        if post_time and (now_ms - post_time) > RING_FRESH_MS:
            # Nueva pero vieja: se registra como vista y no dispara.
            continue
        ring = True
        matched_text = notif_text
        if not post_time:
            logger.info("🕒 Notificación sin postTime: se dispara por ser nueva.")
        break

    previous: Dict[str, int] = dict(seen)
    for notif_id, (post_time, _) in found.items():
        seen[notif_id] = post_time
    # Podar IDs que ya no están activos: permite que el mismo timbre vuelva a
    # disparar en la próxima visita aunque Tuya reutilice la clave.
    for stale_id in [k for k in seen if k not in found]:
        seen.pop(stale_id, None)
    if seen != previous:
        save_seen_notifications(seen)
    return ring, seen, True, matched_text

def monitor_loop() -> None:
    """Bucle principal de monitoreo reactivo"""
    logger.info("🚀 [AUTO-START] Iniciando vigilancia del Timbre M8...")
    
    logger.info("⏳ Esperando estabilización de sistema (5s)...")
    time.sleep(5)

    # 1. Asegurar Infraestructura DE INMEDIATO
    logger.info("🏗️ Verificando sistema Android (Weston+Waydroid)...")
    if not ensure_infrastructure():
        logger.error("❌ No se pudo inicializar la infraestructura básica.")
        # No salimos, reintentaremos en el loop si es necesario

    doorbell_ip, configured = load_doorbell_config()
    doorbell_mac: str = get_setting("TIMBRE_MAC", "").strip().upper()

    if doorbell_mac and not doorbell_ip:
        logger.info(f"🕵️ Timbre identificado por MAC {doorbell_mac}. Resolviendo IP...")
        doorbell_ip = find_ip_by_mac(doorbell_mac) or ""
    elif doorbell_ip:
        logger.info(f"🕵️ Vigilancia armada en {doorbell_ip}")
    else:
        logger.info("🕵️ Timbre sin IP/MAC: detección por notificaciones Tuya (Waydroid).")

    setup_virtual_audio()

    was_online: bool = is_device_online(doorbell_ip)
    last_trigger: float = 0.0
    failures: int = 0
    adb_misses: int = 0
    loop_count: int = 0
    started: float = time.time()
    seen_notifs: Dict[str, int] = load_seen_notifications()
    notif_baseline_ready: bool = False
    last_mac_resolve: float = 0.0

    while True:
        try:
            loop_count += 1

            # Auto-heal ADB tolerante: un parpadeo no es una caída.
            if loop_count % 10 == 0:
                if adb_device_ready(WAYDROID_ADB_DEFAULT):
                    adb_misses = 0
                else:
                    adb_misses += 1
                    logger.warning(f"🔌 ADB no disponible (intento {adb_misses}/3).")
                    if adb_misses >= 3:
                        get_waydroid_ip()
                        if not reconnect_adb():
                            logger.warning("🚑 Reconstruyendo infraestructura Android...")
                            ensure_infrastructure()
                        adb_misses = 0

            # Auto-Heal Streamer (sin lanzar copias duplicadas)
            if loop_count % 5 == 0:
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                    s.settimeout(0.2)
                    if s.connect_ex(('127.0.0.1', 8555)) != 0:
                        # El patrón con corchetes evita que pgrep se matchee a
                        # sí mismo (el shell -c contiene 'streamer.py').
                        running = subprocess.run("pgrep -f '[s]treamer.py'", shell=True, capture_output=True)
                        str_path = find_script("streamer.py")
                        if str_path and running.returncode != 0:
                            logger.info("🎥 Streamer no detectado. Relanzando...")
                            try:
                                _slog2 = open(os.path.join(str(Path.home()), ".config", "Fina", "Logs", "streamer.log"), "a", encoding="utf-8")
                            except Exception:
                                _slog2 = subprocess.DEVNULL  # type: ignore
                            subprocess.Popen([sys.executable, str_path], stdout=_slog2, stderr=subprocess.STDOUT, start_new_session=True)

            # Tuya debe estar corriendo: en stopped=true no recibe push.
            if loop_count % 30 == 0:
                ensure_tuya_running()

            current_online: bool = is_device_online(doorbell_ip) if doorbell_ip else False
            notif_ring: bool = False
            notif_text: str = ""

            if loop_count % 2 == 0:
                if not notif_baseline_ready:
                    # Primer volcado válido: registrar todo como línea base (no dispara).
                    _, seen_notifs, notif_baseline_ready, _ = check_tuya_ring_notification(seen_notifs, notif_baseline_ready)
                elif (time.time() - started) >= STARTUP_GRACE:
                    notif_ring, seen_notifs, notif_baseline_ready, notif_text = check_tuya_ring_notification(seen_notifs, notif_baseline_ready)

            # Fase 2: resolver la IP actual a partir de la MAC estable (máx. cada 2 min).
            if doorbell_mac and not current_online and (time.time() - last_mac_resolve) > 120:
                last_mac_resolve = time.time()
                resolved_ip: Optional[str] = find_ip_by_mac(doorbell_mac) or scan_ip_by_mac(doorbell_mac)
                if resolved_ip and resolved_ip != doorbell_ip:
                    logger.info(f"🔄 IP del timbre actualizada por MAC: {doorbell_ip or '—'} → {resolved_ip}")
                    doorbell_ip = resolved_ip
                    update_settings_api("TIMBRE_IP", resolved_ip)

            # Fase 2: aprender la MAC cuando el timbre responde al ping.
            if not doorbell_mac and current_online and doorbell_ip:
                learned_mac: Optional[str] = get_arp_entry(doorbell_ip)
                if learned_mac:
                    doorbell_mac = learned_mac
                    update_settings_api("TIMBRE_MAC", learned_mac)
                    logger.info(f"🧬 MAC del timbre aprendida: {learned_mac}")

            if not current_online and was_online and doorbell_ip:
                logger.warning(f"📴 Timbre en {doorbell_ip} se ha desconectado.")

            if not current_online and not notif_ring and failures % 10 == 0 and doorbell_ip:
                logger.info(f"⏳ Vigilancia activa... {doorbell_ip} sigue offline (Check #{failures}); notificaciones Tuya activas.")

            if current_online or notif_ring:
                failures = 0
                now: float = time.time()
                # Solo una notificación NUEVA de Tuya dispara el aviso. El ping es diagnóstico.
                if notif_ring:
                    logger.info("🔔 ¡TIMBRE ACTIVADO! (Notificación Tuya)")
                    if notif_text:
                        logger.info(f"📩 Texto detectado: {notif_text[:140]}")
                    if (now - last_trigger) > 60:
                        last_trigger = now
                        # La voz la emite la integración al recibir `doorbell-ring`
                        # (evita el doble aviso). Aquí solo se notifica el evento.
                        api_notify("command", {"name": "doorbell-ring", "payload": {}})
                        print(json.dumps({"type": "event", "name": "doorbell-ring", "payload": {}}), flush=True)

                        # Atender, hablar y colgar por NOMBRE DE NODO (UI Automator).
                        try:
                            subprocess.run(["adb", "connect", WAYDROID_ADB_DEFAULT], capture_output=True, timeout=5) # type: ignore
                            ring_answer_flow()
                        except Exception as e:
                            logger.error(f"❌ Error en el flujo de timbre: {e}")

                        # Cooldown para no repetir
                        last_trigger = time.time()
                        logger.info("⏳ Iniciando cooldown de 60s...")
                        time.sleep(60)

                    else:
                        logger.info("⏳ Ignorando (Cooldown).")

                if current_online:
                    if not was_online and doorbell_ip:
                        logger.info(f"✅ Timbre en línea en {doorbell_ip} (ping). Sin aviso de visita.")
                    was_online = True

            else:
                # OFFLINE DETECTADO
                # LÓGICA ANTI-REBOTE: Requiere 3 fallos consecutivos
                failures += 1
                if failures >= 3:
                    if was_online:
                        logger.info("💤 Timbre desconectado (Confirmado).")
                    was_online = False
            
            time.sleep(CHECK_INTERVAL)
            
        except Exception as e:
            logger.error(f"❌ Error en monitor: {e}")
            time.sleep(5)

if __name__ == "__main__":
    import sys
    mode: str = sys.argv[1] if len(sys.argv) > 1 else ""

    if mode == "--ui-probe":
        ui_probe()

    if mode == "--hangup":
        logger.info("⚡ [HANGUP] Colgado solicitado (por nodo de UI).")
        get_waydroid_ip()
        try:
            subprocess.run(["adb", "connect", WAYDROID_ADB_DEFAULT], capture_output=True, timeout=5) # type: ignore
        except Exception:
            pass
        hang_up_doorbell()
        cleanup_tuya()
        logger.info("✅ Colgado por nodo completado.")
        sys.exit(0)

    if mode == "--trigger":
        logger.info("⚡ [TRIGGER] Activación manual solicitada desde la UI.")

        # Solo lanzar infra si realmente no existe (Check flexible)
        check_proc = subprocess.run("pgrep -f 'weston.*config'", shell=True, capture_output=True)
        if check_proc.returncode != 0:
            logger.info("⚠️ Infraestructura no detectada. Activando proactivamente...")
            ensure_infrastructure()

        # Stream con Weston headless: solo despertar la pantalla de Android.
        logger.info("🖥️ Despertando pantalla para el stream...")
        ensure_screen_awake()

        # Notificar a la UI
        api_notify("state", {"process": "Stream en curso...".upper()})

        sys.exit(0)

    try:
        monitor_loop()
    except KeyboardInterrupt:
        logger.info("⏹ Monitoreo detenido.")
    except Exception as fatal:
        logger.error(f"💥 Fatal: {fatal}")
        sys.exit(1)
