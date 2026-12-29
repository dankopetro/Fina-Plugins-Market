#!/usr/bin/env python3
import time
import shutil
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

# Runtime del timbre con app (ADB físico / Waydroid). La importación no tiene
# efectos secundarios: la detección se hace recién al iniciar cada modo.
_PLUGIN_DIR: str = os.path.dirname(os.path.abspath(__file__))
if _PLUGIN_DIR not in sys.path:
    sys.path.insert(0, _PLUGIN_DIR)
try:
    import waydroid_runtime as _runtime
except Exception:
    _runtime = None  # type: ignore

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
        # LLAMADA CONECTADA (Tuya actual, capturado en vivo 2026-12-13):
        #   fl_single_talk [84,727][435,772] con texto "Mantener para hablar".
        # No existe camera_full_talk_btn en esta versión.
        "com.tuya.smart:id/fl_single_talk",
        "com.tuya.smart:id/ll_single_talk_button",
        "com.tuya.smart:id/iv_single_talk_icon",
        "com.tuya.smart:id/tv_single_talk",
        "com.tuya.smart:id/camera_full_talk_btn",
        "com.tuya.smart:id/camera_full_talk_rl",
        "com.tuya.smart:id/camera_full_talking_btn",
        "com.tuya.smart:id/cl_press_to_talk_panel",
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
# Diálogo de ANR de Android ("Tuya no responde"): al negociar el video con
# red inestable la app se cuelga y bloquea todos los toques.
ANR_CLOSE_SELECTORS: Tuple[List[str], List[str], List[str]] = (
    ["android:id/aerr_close"],
    ["cerrar app", "close app"],
    ["cerrar app", "close app"],
)
ANR_WAIT_SELECTORS: Tuple[List[str], List[str], List[str]] = (
    ["android:id/aerr_wait"],
    ["esperar", "wait"],
    ["esperar", "wait"],
)
ANR_TITLE_KEYWORDS: Tuple[str, ...] = (
    "no responde", "no esta respondiendo", "isn't responding",
    "is not responding", "not responding",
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
# Último XML válido: evita un dump extra sólo para guardar diagnóstico (durante
# el video cada dump pesa y puede colgar la app).
LAST_UI_XML: str = ""
LAST_UI_XML_TS: float = 0.0  # momento del último dump válido (ahorro de latencia)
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
    """Detecta el target ADB del runtime (Android físico o Waydroid)."""
    global WAYDROID_ADB_DEFAULT
    if _runtime is not None:
        try:
            rt_info: Dict[str, Any] = _runtime.detect_runtime()
            target: str = str(rt_info.get("adb_target") or "")
            if rt_info.get("state") == "ready" and target:
                WAYDROID_ADB_DEFAULT = target
                logger.info(f"✨ Runtime detectado ({rt_info.get('kind')}): {target}")
                return target
            if rt_info.get("kind") == "waydroid" and rt_info.get("ip"):
                ip_rt: str = str(rt_info.get("ip"))
                WAYDROID_ADB_DEFAULT = f"{ip_rt}:5555"
                return WAYDROID_ADB_DEFAULT
        except Exception:
            pass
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


def runtime_available_or_allowed() -> bool:
    """True si hay runtime listo o si el flavor permite el arranque legado.

    En Fina Seinen (sin Waydroid ni ADB con app) el monitor sale limpio en vez
    de intentar instalar/reiniciar Android. En Fina Ergen se conserva el
    comportamiento histórico de auto-arranque.
    """
    if _runtime is None:
        return True
    try:
        rt_info: Dict[str, Any] = _runtime.detect_runtime(force=True)
        if rt_info.get("state") == "ready":
            return True
        if _runtime.allow_waydroid_autostart():
            return True
        logger.warning(f"⚠️ Timbre con app sin runtime disponible: {rt_info.get('detail', '')}")
        return False
    except Exception as e:
        logger.warning(f"⚠️ No se pudo detectar el runtime del timbre: {e}")
        return False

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
    """Verifica conectividad IP rápida.

    El timbre M8 duerme la radio Wi-Fi entre ráfagas: un solo paquete con 1 s
    de espera fallaba seguido (visto 2026-12-13: ping manual 3/3 OK mientras
    el monitor lo daba por desconectado) y disparaba falsos "desconectado" y
    escaneos por MAC. Con 2 paquetes y 2 s alcanza con que responda uno.
    """
    if not ip: return False
    try:
        res = subprocess.run(["ping", "-c", "2", "-W", "2", ip], capture_output=True, timeout=4) # type: ignore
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


# OUIs de dispositivos Tuya: permiten reencontrar el timbre si cambió de IP.
TUYA_OUIS: Tuple[str, ...] = ("34:5B:BB", "18:69:D8", "10:D5:61")


def scan_tuya_oui() -> Optional[str]:
    """Busca un dispositivo Tuya en la LAN cuando TIMBRE_IP quedó obsoleto.

    Sólo devuelve una IP si hay un candidato único (varios dispositivos Tuya
    en la red harían la elección ambigua).
    """
    local_ip: Optional[str] = get_local_ip()
    if not local_ip:
        return None
    subnet: str = ".".join(local_ip.split(".")[:3])

    def ping_host(host: str) -> None:
        try:
            subprocess.run(
                ["ping", "-c", "1", "-W", "1", host],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=2,
            )
        except Exception:
            pass

    try:
        with ThreadPoolExecutor(max_workers=50) as executor:
            list(executor.map(ping_host, [f"{subnet}.{i}" for i in range(1, 255)]))
    except Exception:
        pass
    try:
        res = subprocess.run(["ip", "neigh"], capture_output=True, text=True, timeout=2)
        found: List[str] = []
        for line in res.stdout.splitlines():
            upper: str = line.upper()
            if any(oui in upper for oui in TUYA_OUIS):
                parts: List[str] = line.split()
                if parts:
                    found.append(parts[0])
        if len(found) == 1:
            return found[0]
        if len(found) > 1:
            logger.info(f"🔎 Varios dispositivos Tuya en la LAN: {', '.join(found)}")
    except Exception:
        pass
    return None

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


def _piper_module_available() -> bool:
    """True si piper1-gpl está instalado como módulo en este Python."""
    try:
        import importlib.util
        return importlib.util.find_spec("piper") is not None
    except Exception:
        return False


def _find_piper() -> Optional[str]:
    """Localiza el binario de Piper (mismas rutas que usa utils.py)."""
    candidates: List[str] = [
        shutil.which("piper") or "",
        shutil.which("piper-x86_64-unknown-linux-gnu") or "",
        # Fina Seinen (.deb/.AppImage instala bajo /usr/lib/Fina Seinen)
        "/usr/lib/Fina Seinen/binaries/piper-x86_64-unknown-linux-gnu",
        "/usr/lib/Fina Seinen/binaries/piper",
        "/usr/lib/Fina Seinen/_up_/binaries/piper-x86_64-unknown-linux-gnu",
        "/usr/lib/Fina Seinen/_up_/binaries/piper",
        "/usr/lib/fina-seinen/binaries/piper-x86_64-unknown-linux-gnu",
        "/usr/lib/fina-seinen/binaries/piper",
        "/usr/lib/fina-seinen/_up_/binaries/piper-x86_64-unknown-linux-gnu",
        # Fina Ergen (instalación lowercase y .deb "Fina-Ergen Lite")
        "/usr/lib/fina-ergen/binaries/piper-x86_64-unknown-linux-gnu",
        "/usr/lib/fina-ergen/binaries/piper",
        "/usr/lib/fina-ergen/_up_/binaries/piper-x86_64-unknown-linux-gnu",
        "/usr/lib/Fina-Ergen Lite/binaries/piper-x86_64-unknown-linux-gnu",
        "/usr/lib/Fina-Ergen Lite/binaries/piper",
        "/usr/lib/Fina-Ergen Lite/_up_/binaries/piper-x86_64-unknown-linux-gnu",
        "/usr/lib/Fina-Ergen Lite/_up_/binaries/piper",
        "/usr/bin/piper-x86_64-unknown-linux-gnu",
        "/usr/bin/piper",
        "/usr/local/bin/piper",
        str(Path.home() / ".local" / "bin" / "piper"),
    ]
    root: Optional[str] = find_project_root()
    if root:
        candidates += [
            os.path.join(root, "binaries", "piper-x86_64-unknown-linux-gnu"),
            os.path.join(root, "binaries", "piper", "piper"),
            os.path.join(root, "src-tauri", "binaries", "piper-x86_64-unknown-linux-gnu"),
            os.path.join(root, "piper-x86_64-unknown-linux-gnu"),
            os.path.join(root, "piper"),
        ]
    for cand in candidates:
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


def _voice_model_dirs() -> List[Path]:
    """Carpetas de modelos de voz de la instalación activa (respeta XDG)."""
    dirs: List[Path] = [Path(get_config_dir()) / "voice_models"]
    custom: str = get_setting("VOICE_MODELS_PATH", "")
    if custom:
        custom_path: Path = Path(custom).expanduser()
        if custom_path.suffix.lower() == ".onnx" and custom_path.parent.is_dir():
            dirs.insert(0, custom_path.parent)
        elif custom_path.is_dir():
            dirs.insert(0, custom_path)
    out: List[Path] = []
    seen: set[str] = set()
    for d in dirs:
        key: str = str(d)
        if key not in seen:
            seen.add(key)
            out.append(d)
    return out


def _find_voice_models() -> List[str]:
    """Modelos de voz disponibles para el timbre, en orden de preferencia.

    Respeta la voz elegida en settings.json y evita depender de rutas fijas
    de Ergen: en Seinen la configuración puede vivir bajo XDG_CONFIG_HOME.
    """
    dirs: List[Path] = _voice_model_dirs()
    models: List[str] = []
    seen: set[str] = set()

    def add(cand: Optional[Path]) -> None:
        if cand is None or not cand.is_file():
            return
        key: str = str(cand)
        if key not in seen:
            seen.add(key)
            models.append(key)

    selected: str = get_setting("VOICE_MODEL", "")
    if selected:
        sel_path: Path = Path(selected).expanduser()
        if sel_path.is_file() and sel_path.suffix.lower() == ".onnx":
            add(sel_path)
        else:
            for d in dirs:
                add(d / os.path.basename(selected))
                if not os.path.basename(selected).endswith(".onnx"):
                    add(d / f"{os.path.basename(selected)}.onnx")

    # Preferidas compatibles con ambos Piper (voz elegida por Seinen primero).
    preferred: Tuple[str, ...] = (
        "es_MX-ald-medium.onnx", "es_AR-daniela-high.onnx",
        "es_MX-claude-high.onnx", "es_MX-laura-high.onnx",
        "es_MX-ald-low.onnx", "miro_es-ES.onnx",
    )
    for d in dirs:
        for name in preferred:
            add(d / name)
        for pattern in ("es_*-high.onnx", "es_*-medium.onnx", "es_*.onnx", "*.onnx"):
            for hit in sorted(d.glob(pattern)):
                add(hit)
    return models


def _find_voice_model() -> Optional[str]:
    """Primer modelo de voz disponible (compatibilidad con pruebas)."""
    models: List[str] = _find_voice_models()
    return models[0] if models else None


def _piper_libs_dir(piper: Optional[str]) -> str:
    """Directorio con las .so y espeak-ng-data bundleados de Piper."""
    candidates: List[str] = [
        "/usr/lib/Fina Seinen/binaries/piper",
        "/usr/lib/fina-seinen/binaries/piper",
        "/usr/lib/Fina Seinen/_up_/binaries/piper",
        "/usr/lib/fina-seinen/_up_/binaries/piper",
        "/usr/lib/fina-ergen/binaries/piper",
        "/usr/lib/Fina-Ergen Lite/binaries/piper",
        "/usr/lib/Fina-Ergen Lite/binaries",
        "/usr/lib/Fina-Ergen Lite/_up_/binaries/piper",
        "/usr/lib/Fina-Ergen Lite/_up_/binaries",
    ]
    if piper:
        piper_dir: str = os.path.dirname(piper)
        candidates += [os.path.join(piper_dir, "piper"), piper_dir]
    for libs in candidates:
        if not libs:
            continue
        if (os.path.isfile(os.path.join(libs, "libpiper_phonemize.so.1"))
                or os.path.isfile(os.path.join(libs, "libpiper_phonemize.so"))
                or os.path.isdir(os.path.join(libs, "espeak-ng-data"))):
            return libs
    return ""


def synthesize_doorbell_voice(text: str) -> Optional[str]:
    """Sintetiza el saludo a WAV con Piper directo, SIN pasar por utils.py.

    Medido en vivo (2026-12-13, 12:11): `utils.py speak` tarda ~4,5 s sólo en
    importar, y el PTT se soltaba antes de que Fina empezara a hablar. Además
    utils reproduce con `aplay`, que ignora el sink virtual. Acá se sintetiza
    ANTES de presionar el PTT y se reproduce bloqueante al sink FinaVoice.

    Soporta piper1-gpl como módulo Python y el binario bundleado (Seinen/Ergen).
    """
    use_module: bool = _piper_module_available()
    piper: Optional[str] = None if use_module else _find_piper()
    models: List[str] = _find_voice_models()
    if not use_module:
        # El binario bundleado (rhasspy 2023) crashea con es_MX-ald-medium/low
        # (phoneme "aɪ" multi-codepoint). Probarlo primero costaba ~1 s de
        # error y recién después caía a otro modelo: priorizar los compatibles
        # (claude-high/laura/daniela) y dejar ald al final solo como último recurso.
        def _bin_rank(path: str) -> int:
            base: str = os.path.basename(path)
            if "es_MX-ald-" in base:
                return 3
            if "claude-high" in base:
                return 0
            if "laura-high" in base:
                return 1
            if "daniela" in base:
                return 2
            return 1
        models = sorted(models, key=_bin_rank)
    if not models or (not use_module and not piper):
        logger.warning(
            f"[UI] Piper no disponible para sintetizar (module={use_module}, piper={piper}, modelos={len(models)})."
        )
        return None
    wav_path: str = f"/tmp/fina_doorbell_voice_{os.getpid()}.wav"
    libs_dir: str = _piper_libs_dir(piper)
    env: Dict[str, str] = dict(os.environ)
    if libs_dir:
        env["LD_LIBRARY_PATH"] = libs_dir + os.pathsep + env.get("LD_LIBRARY_PATH", "")
        espeak_data: str = os.path.join(libs_dir, "espeak-ng-data")
        if os.path.isdir(espeak_data):
            env["ESPEAK_DATA_PATH"] = espeak_data
    else:
        espeak_data = ""
    for model in models:
        try:
            started: float = time.time()
            try:
                os.remove(wav_path)
            except Exception:
                pass
            if use_module:
                # piper1-gpl: CLI distinta (guiones medios, sin --espeak-data).
                cmd: List[str] = [
                    sys.executable, "-m", "piper",
                    "--model", model, "--length-scale", "1.3",
                    "--output-file", wav_path,
                ]
            else:
                cmd = [str(piper), "--model", model, "--length_scale", "1.3"]
                if espeak_data and os.path.isdir(espeak_data):
                    cmd += ["--espeak-data", espeak_data]
                cmd += ["--output_file", wav_path]
            res = subprocess.run(
                cmd,
                input=(text.replace("\n", " ") + "\n"),
                capture_output=True, text=True, timeout=25, env=env,
            )
            if res.returncode == 0 and os.path.isfile(wav_path) and os.path.getsize(wav_path) > 0:
                logger.info(
                    f"[UI] Voz sintetizada en {time.time() - started:.1f}s "
                    f"({os.path.getsize(wav_path)} bytes, modelo={os.path.basename(model)})."
                )
                return wav_path
            logger.warning(
                f"[UI] Piper falló con {os.path.basename(model)} (rc={res.returncode}): "
                f"{(res.stderr or '')[:200]}"
            )
        except Exception as e:
            logger.warning(f"[UI] Error sintetizando voz con {os.path.basename(model)}: {e}")
    return None


def play_to_virtual_sink(wav_path: str) -> bool:
    """Reproduce el WAV en el sink virtual y ESPERA a que termine (bloqueante).

    paplay honra el destino (`--device=FinaVoice`); aplay no, por eso utils
    no servía para esto. El llamador mantiene el PTT presionado mientras tanto.
    """
    try:
        res = subprocess.run(
            ["paplay", f"--device={VIRTUAL_SINK_NAME}", wav_path],
            capture_output=True, timeout=25,
        )
        if res.returncode == 0:
            return True
        logger.warning(f"[UI] paplay falló (rc={res.returncode}): {(res.stderr or b'')[:200]!r}")
    except Exception as e:
        logger.warning(f"[UI] Error reproduciendo al sink virtual: {e}")
    return False


def _remove_wav(wav_path: Optional[str]) -> None:
    if wav_path:
        try:
            os.remove(wav_path)
        except Exception:
            pass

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
    """Garantiza que Tuya esté vivo y EN PRIMER PLANO.

    Medido en vivo (2026-12-13): con la app en background Android la marca
    idle, bloquea la vibración, no publica la notificación de llamada y deja
    el botón de atender deshabilitado. En primer plano la pantalla de llamada
    se abre en ~90 ms y el botón se habilita en ~3 s.
    """
    try:
        act: str = focused_activity().lower()
        if CALL_ACTIVITY_HINT.lower() in act:
            return  # Hay una llamada al frente: no interferir.
        res = adb(["shell", "pidof", "com.tuya.smart"], timeout=4)
        alive: bool = res.returncode == 0 and bool((res.stdout or "").strip())
        if alive and "tuya" in act:
            return  # Ya está corriendo y visible.
        logger.info("📱 Asegurando Tuya en primer plano (push + botón habilitado)...")
        adb(["shell", "am", "start", "-n", "com.tuya.smart/com.smart.ThingSplashActivity"], timeout=8)
        time.sleep(1.0 if alive else 2.0)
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


def ui_dump(timeout: float = 6.0, attempts: int = 2) -> Optional[str]:
    """Volca la jerarquía de UI con UI Automator y devuelve el XML.

    Reintenta con `--compressed` (la animación de la notificación puede romper
    el primer intento). Devuelve None si no fue posible. `attempts=1` para
    los chequeos urgentes (post-colgar) donde reintentar cuesta segundos.
    """
    global LAST_UI_XML, LAST_UI_XML_TS
    for attempt in range(attempts):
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
                LAST_UI_XML = xml
                LAST_UI_XML_TS = time.time()
                return xml
        except Exception:
            pass
        time.sleep(0.4)
    return None


def anr_dialog_present(xml: Optional[str] = None) -> bool:
    """True si está visible el diálogo de ANR ("Tuya no responde")."""
    text: str = _norm(xml if xml is not None else (ui_dump(timeout=4.0) or ""))
    if not text:
        return False
    return any(_norm(key) in text for key in ANR_TITLE_KEYWORDS)


def recover_from_anr(reason: str = "") -> bool:
    """Recupera Tuya de un ANR: primero "Esperar"; si sigue, "Cerrar app".

    En vivo (2026-12-13, 11:41) el diálogo de ANR dejó la llamada colgada y
    bloqueó todos los toques: sin esto el monitor quedaba "esperando conexión"
    hasta agotar el tiempo y el colgar caía sobre el diálogo.

    Cada toque se VERIFICA con un volcado nuevo: tras "Esperar" el diálogo
    puede tardar en reaparecer (si la app sigue colgada) y un toque a
    "Cerrar app" en plena transición cae sobre la ventana de abajo y no
    cierra nada (real 11:55: el proceso sobrevivió a un primer intento).
    """
    xml: Optional[str] = ui_dump(timeout=4.0)
    if not anr_dialog_present(xml):
        return False
    logger.warning(f"🧯 ANR detectado{(' (' + reason + ')') if reason else ''}: recuperando Tuya...")

    wait_node: Optional[Dict[str, Any]] = find_node(xml or "", ANR_WAIT_SELECTORS)
    if wait_node:
        tap_node(wait_node)
        time.sleep(5.0)
        xml = ui_dump(timeout=4.0)
        if not anr_dialog_present(xml):
            logger.info("✅ Tuya respondió tras 'Esperar'.")
            return True

    for attempt in range(3):
        close_node: Optional[Dict[str, Any]] = find_node(xml or "", ANR_CLOSE_SELECTORS)
        if not close_node:
            break
        logger.warning("⛔ Tuya sigue colgada: cerrando la app para dejarla sana.")
        tap_node(close_node)
        time.sleep(2.5)
        xml = ui_dump(timeout=4.0)
        if not anr_dialog_present(xml):
            break
        logger.warning(f"[UI] El diálogo ANR sigue visible (intento {attempt + 1}/3).")
    ensure_tuya_running()
    return True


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
            "enabled": elem.attrib.get("enabled", "true") == "true",
            "clickable": elem.attrib.get("clickable", "false") == "true",
            "long_clickable": elem.attrib.get("long-clickable", "false") == "true",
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


def tap_node(node: Dict[str, Any]) -> bool:
    """Toca el centro del nodo. True si ADB devolvió OK (sin timeout)."""
    x, y = node_center(node)
    logger.info(
        f"[UI] Tocado nodo id={node['id'] or '—'} texto={node['text']!r} "
        f"bounds={node['bounds']} → ({x},{y})"
    )
    try:
        # 10s + 1 reintento: con la app ocupada decodificando video, ADB puede
        # tardar en devolver el OK del `input tap` (timeouts de 4s y 6s vistos
        # en vivo: 2026-12-14 12:22 el tap de colgar travó los 6s).
        adb(["shell", "input", "tap", str(x), str(y)], timeout=10)
        return True
    except Exception as e:
        logger.warning(f"[UI] Falló el tap en ({x},{y}): {e}; reintentando una vez...")
        try:
            adb(["shell", "input", "tap", str(x), str(y)], timeout=10)
            return True
        except Exception as e2:
            logger.warning(f"[UI] Reintento del tap en ({x},{y}) también falló: {e2}")
            return False


def tap_screen(rx: float, ry: float) -> bool:
    """Toca una posición relativa (0..1) de la pantalla."""
    width, height = screen_size()
    try:
        adb(["shell", "input", "tap", str(int(width * rx)), str(int(height * ry))], timeout=6)
        return True
    except Exception:
        return False


def screen_size() -> Tuple[int, int]:
    try:
        res = adb(["shell", "wm", "size"], timeout=3)
        match = re.search(r"(\d+)x(\d+)", res.stdout or "")
        if match:
            return int(match.group(1)), int(match.group(2))
    except Exception:
        pass
    return (450, 820)


def _parse_focused_activity(out: str) -> str:
    """Extrae `paquete/Actividad` del foco entre TODOS los mCurrentFocus.

    El volcado trae un mCurrentFocus por display/sección y el primero no
    siempre es la app al frente (real 2026-12-13 11:12: FallbackHome primero,
    la llamada de Tuya después -> el monitor quedó ciego a un timbre real).
    Se prefiere cualquier match que contenga "tuya" (minúsculas).
    """
    matches: List[str] = re.findall(r"mCurrentFocus=Window\{([^}]*)\}", out)
    parsed: List[str] = []
    for inside in matches:
        parts: List[str] = [p for p in inside.split() if "/" in p]
        if parts:
            parsed.append(parts[-1])
    if not parsed:
        fallback = re.findall(r"\b([A-Za-z0-9_.]+/[A-Za-z0-9_.$]+)\b", out)
        return fallback[-1] if fallback else ""
    for cand in parsed:
        if "tuya" in cand.lower():
            return cand
    return parsed[0]


def focused_activity() -> str:
    """Devuelve `paquete/Actividad` de la ventana con foco.

    OJO: `dumpsys window` imprime `mCurrentFocus=Window{2cd1d71 u0 pkg/Act}`;
    cortar por el primer espacio devolvía solo `Window{2cd1d71` y la detección
    por actividad nunca funcionaba (bug real detectado 2026-12-13).
    Además hay varios mCurrentFocus (uno por display): se prefiere el de Tuya.
    """
    try:
        res = adb(["shell", "dumpsys", "window", "windows"], timeout=4)
        return _parse_focused_activity(res.stdout or "")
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


# Actividad que Tuya abre sola al tocar el timbre (capturada en vivo 2026-12-13).
CALL_ACTIVITY_HINT: str = "NewDoorBellDirectCameraActivity"


def call_screen_visible() -> bool:
    """True si la pantalla de llamada del timbre tiene el foco."""
    return CALL_ACTIVITY_HINT.lower() in focused_activity().lower()


def _screencap_img():
    """Captura de pantalla cruda (BGR) o None. No recorre la UI de la app."""
    try:
        import cv2
        import numpy as np

        res = subprocess.run(
            ["adb", "-s", WAYDROID_ADB_DEFAULT, "exec-out", "screencap", "-p"],
            capture_output=True, timeout=6,
        )
        if res.returncode != 0 or not res.stdout:
            return None
        return cv2.imdecode(np.frombuffer(res.stdout, dtype=np.uint8), cv2.IMREAD_COLOR)
    except Exception:
        return None


def _screencap_state() -> str:
    """Estado de la pantalla de llamada por captura (sin UI Automator).

    Devuelve "incoming_enabled" (botón verde sólido), "connected" (barra
    inferior clara sin botón verde), "incoming_disabled" o "unknown".
    La captura vía SurfaceFlinger no recorre el hilo de UI de la app: es
    solo una pista para esperar sin volcados; las decisiones se confirman
    con un dump puntual (enabled/PTT por nodo, como siempre).
    """
    try:
        img = _screencap_img()
        if img is None or img.shape[0] < 772 or img.shape[1] < 450:
            return "unknown"
        patch = img[731:752, 326:348].astype(int)  # centro del botón verde (337,741)
        means = patch.mean(axis=(0, 1))  # BGR
        green_strong: bool = means[1] > 90 and (means[1] - (means[0] + means[2]) / 2.0) > 35
        if green_strong:
            return "incoming_enabled"
        bar = img[727:772, 84:435].astype(int)  # barra inferior completa
        if bar.size and float(bar.mean()) > 110:
            return "connected"
        return "incoming_disabled"
    except Exception:
        return "unknown"


def _liveview_fail_exit(fail_msg: str) -> bool:
    """Salida honesta del intento de vista en vivo: aviso hablado + cierre del panel.

    Sin esto el panel quedaba mostrando el spinner/"en reposo" para siempre
    (real 2026-12-14 20:42: "Está construyendo un canal cifrado..." y el
    timbre se durmió a mitad de la negociación).
    """
    if fail_msg:
        speak_local(fail_msg)
    try:
        api_notify("command", {"name": "doorbell-close-window", "payload": {}})
        print(json.dumps({"type": "event", "name": "doorbell-close-window", "payload": {}}), flush=True)
    except Exception:
        pass
    return False


PREVIEW_BUDGET_DEFAULT: int = 10


def _preview_state_path() -> str:
    return os.path.join(os.path.expanduser("~"), ".config", "Fina", "doorbell_preview_state.json")


def _load_preview_state() -> Dict[str, Any]:
    """Contador diario de vistas previas con limite APRENDIDO.

    El cupo diario de vista previa de Tuya (error -23) no es publico ni
    visible en la consola de desarrollador (es de la cuenta de la app de
    consumo): se aprende cuando se recibe el -23 y se persiste hasta el
    dia siguiente. Sin dato, presupuesto asumido conservador de 10.
    """
    today: str = time.strftime("%Y-%m-%d")
    st: Dict[str, Any] = {"date": today, "attempts": 0, "learned_limit": None}
    try:
        with open(_preview_state_path(), "r", encoding="utf-8") as fh:
            saved = json.load(fh)
        if isinstance(saved, dict):
            st["learned_limit"] = saved.get("learned_limit")
            if saved.get("date") == today:
                st["attempts"] = int(saved.get("attempts", 0) or 0)
    except Exception:
        pass
    return st


def _save_preview_state(st: Dict[str, Any]) -> None:
    try:
        with open(_preview_state_path(), "w", encoding="utf-8") as fh:
            json.dump(st, fh)
    except Exception:
        pass


def _preview_budget(st: Dict[str, Any]) -> int:
    learned = st.get("learned_limit")
    return int(learned) if isinstance(learned, int) and learned > 0 else PREVIEW_BUDGET_DEFAULT


def _emit_preview_state(st: Dict[str, Any]) -> None:
    """Publica el estado del contador para el badge regresivo del panel."""
    budget: int = _preview_budget(st)
    payload: Dict[str, Any] = {
        "attempts": int(st.get("attempts", 0)),
        "budget": budget,
        "remaining_est": max(budget - int(st.get("attempts", 0)), 0),
        "learned_limit": st.get("learned_limit"),
    }
    try:
        api_notify("command", {"name": "doorbell-preview-state", "payload": payload})
    except Exception:
        pass


def _emit_preview_quota(st: Dict[str, Any]) -> None:
    """Avisa al core (voz localizada del cupo) y refresca el badge."""
    _emit_preview_state(st)
    try:
        api_notify("command", {"name": "doorbell-preview-quota", "payload": {}})
        print(json.dumps({"type": "event", "name": "doorbell-preview-quota", "payload": {}}), flush=True)
    except Exception:
        pass


def liveview_doorbell(fail_msg: str = "") -> bool:
    """Abre la vista en vivo del timbre desde el home (ventana post-toque).

    Por nodos: home -> tv_enter_panel ("Ver el Dispositivo") -> zona de
    video (nodo "en reposo") -> confirmar movimiento por captura + dump sin
    reposo. Solo despierta si el timbre está en su ventana despierta tras un
    toque; dormido, la app no lo puede despertar (probado en vivo).
    """
    ensure_screen_awake()
    act: str = focused_activity()
    if CALL_ACTIVITY_HINT.lower() in act.lower():
        logger.info("[UI] Ya hay una llamada al frente; la vista ya está en pantalla.")
        return True

    # Gate por cupo aprendido: si hoy ya se alcanzo el limite real (detectado
    # por un -23 previo), ni se intenta — ahorra cupo server-side y tiempo.
    pst: Dict[str, Any] = _load_preview_state()
    if isinstance(pst.get("learned_limit"), int) and int(pst.get("attempts", 0)) >= int(pst["learned_limit"]):
        logger.warning(f"[UI] Limite de vista previa aprendido alcanzado ({pst.get('attempts')}/{pst['learned_limit']} hoy); no se intenta.")
        _emit_preview_quota(pst)
        return _liveview_fail_exit("")
    if int(pst.get("attempts", 0)) >= PREVIEW_BUDGET_DEFAULT and pst.get("learned_limit") is None:
        logger.warning("[UI] Presupuesto asumido de vistas previas alcanzado sin limite aprendido aun; se intenta igual para aprenderlo.")

    enter_selectors: Tuple[List[str], List[str], List[str]] = (
        ["com.tuya.smart:id/tv_enter_panel"],
        ["ver el dispositivo"],
        ["ver el dispositivo"],
    )
    xml: Optional[str] = ui_dump(timeout=4.0)
    node: Optional[Dict[str, Any]] = find_node(xml, enter_selectors) if xml else None
    if not node:
        adb(["shell", "am", "start", "-n", "com.tuya.smart/com.thingclips.smart.hometab.activity.FamilyHomeActivity"], timeout=8)
        time.sleep(2.5)
        xml = ui_dump(timeout=4.0)
        node = find_node(xml, enter_selectors) if xml else None
    if not node:
        logger.warning("[UI] No se encontró 'Ver el Dispositivo' en el home de Tuya.")
        return _liveview_fail_exit(fail_msg)

    pst["attempts"] = int(pst.get("attempts", 0)) + 1
    _save_preview_state(pst)
    _emit_preview_state(pst)
    tap_node(node)
    logger.info("[UI] Abriendo página del dispositivo (Ver el Dispositivo)...")
    time.sleep(3.0)

    xml = ui_dump(timeout=4.0)
    reposo_selectors: Tuple[List[str], List[str], List[str]] = ([], ["en reposo"], ["en reposo"])
    zone: Optional[Dict[str, Any]] = find_node(xml, reposo_selectors) if xml else None
    if zone:
        tap_node(zone)
    else:
        logger.info("[UI] Sin nodo 'en reposo' en la página del dispositivo; tocando centro de video.")
        adb(["shell", "input", "tap", "225", "389"], timeout=6)

    # Confirmar video en movimiento por captura (sin dumps repetidos) o por
    # chequeos periódicos sin "en reposo". NUNCA salir con BACK al fallar:
    # si Tuya todavía está conectando ("configurando transmisión"), un BACK
    # nuestro corta la sesión que el usuario está mirando (real 11:42).
    # Textos de negociación ("canal cifrado", "configurando", ...) = EN
    # CURSO, no éxito: antes el chequeo "sin reposo" confirmaba en falso
    # mientras Tuya construía el canal y el timbre se dormía a mitad de
    # camino dejando el spinner eterno (real 20:42-20:43). Si persiste
    # >20 s se re-toca el centro de video una sola vez; si el dump dice
    # "en reposo", el equipo ya se durmió: salida honesta.
    negotiating_texts: Tuple[str, ...] = ("canal cifrado", "configurando", "recuperando", "conectando")
    deadline: float = time.time() + 60
    prev_gray = None
    moving_polls: int = 0
    last_check: float = 0.0
    negotiating_since: Optional[float] = None
    retapped: bool = False
    device_asleep: bool = False
    quota_hit: bool = False
    while time.time() < deadline:
        img = _screencap_img()
        if img is not None:
            try:
                import cv2

                gray = cv2.cvtColor(cv2.resize(img, (112, 205)), cv2.COLOR_BGR2GRAY).astype(int)
                if prev_gray is not None and float(abs(gray - prev_gray).mean()) > 1.2:
                    moving_polls += 1
                    if moving_polls >= 2:
                        xml2: Optional[str] = ui_dump(timeout=4.0)
                        if xml2 and "en reposo" not in xml2 and not any(t in xml2.lower() for t in negotiating_texts):
                            logger.info("[UI] Vista en vivo del timbre confirmada (movimiento + sin reposo ni negociación).")
                            return True
                        moving_polls = 0
                else:
                    moving_polls = 0
                prev_gray = gray
            except Exception:
                pass
        if time.time() - last_check >= 8:
            last_check = time.time()
            xml3: Optional[str] = ui_dump(timeout=4.0)
            if xml3:
                low3: str = xml3.lower()
                if "en reposo" in low3:
                    logger.warning("[UI] El dispositivo entró en reposo durante la negociación de la vista en vivo.")
                    device_asleep = True
                    break
                if "límite máximo" in low3 or "vista previa" in low3 or "(-23)" in low3:
                    # Cupo/concurrencia de vista previa de Tuya (error -23):
                    # re-tocar acá solo empeora (otra sesión de preview).
                    # Cortar ya, con la salida honesta (real 20:54).
                    logger.warning("[UI] Tuya alcanzó el límite de vista previa (-23); no se reintenta en este intento.")
                    quota_hit = True
                    break
                if any(t in low3 for t in negotiating_texts):
                    now_n: float = time.time()
                    if negotiating_since is None:
                        negotiating_since = now_n
                        logger.info("[UI] Tuya está construyendo el canal de video (negociación en curso)...")
                    elif now_n - negotiating_since > 20 and not retapped:
                        retapped = True
                        logger.info("[UI] La negociación persiste >20s; re-tocando el centro de video una vez.")
                        try:
                            adb(["shell", "input", "tap", "225", "389"], timeout=10)
                        except Exception as e:
                            logger.warning(f"[UI] El re-toque del centro de video falló: {e}")
                elif "TRCTSmartCameraPanelActivity" in focused_activity():
                    logger.info("[UI] Vista en vivo del timbre confirmada por dump (sin reposo ni negociación).")
                    return True
                else:
                    negotiating_since = None
        time.sleep(0.8)

    if quota_hit:
        logger.warning("[UI] Vista en vivo no disponible por límite de Tuya (-23). Las llamadas no se ven afectadas.")
        # Aprender el limite real de hoy: los intentos hechos hasta el -23.
        pst["learned_limit"] = int(pst.get("attempts", 0))
        _save_preview_state(pst)
        _emit_preview_quota(pst)
        return _liveview_fail_exit("")
    elif device_asleep:
        logger.warning("[UI] La cámara del timbre se durmió antes de completar el canal de video.")
    else:
        logger.warning("[UI] La cámara del timbre no despertó (¿fuera de la ventana post-toque?).")
    # Sin BACK a propósito: la página del dispositivo puede estar todavía
    # conectando; el panel se cierra con aviso hablado (ver _liveview_fail_exit).
    return _liveview_fail_exit(fail_msg)


def close_liveview() -> bool:
    """Sale de la vista en vivo del timbre (página del dispositivo) al home.

    BACK desde TRCTSmartCameraPanelActivity vuelve a FamilyHomeActivity;
    se verifica el foco posterior. No toca coordenadas: es la navegación
    nativa de la propia app (salir de la página del dispositivo).
    """
    act: str = focused_activity()
    if "TRCTSmartCameraPanelActivity" not in act:
        logger.info("[UI] No está la página del dispositivo al frente; nada que cerrar.")
        return False
    # BACK puede caer primero en el nivel reproductor (RN): hasta 2 intentos
    # verificando foco; si persiste, se navega al home explícitamente.
    for attempt in range(2):
        adb(["shell", "input", "keyevent", "KEYCODE_BACK"], timeout=4)
        time.sleep(2.0)
        act2: str = focused_activity()
        if "FamilyHomeActivity" in act2 or "hometab" in act2.lower():
            logger.info(f"[UI] Vista en vivo cerrada al home (intento {attempt + 1}).")
            return True
        logger.info(f"[UI] BACK #{attempt + 1} no salió del panel (foco: {act2}); reintentando...")
    adb(["shell", "am", "start", "-n", "com.tuya.smart/com.thingclips.smart.hometab.activity.FamilyHomeActivity"], timeout=8)
    time.sleep(2.0)
    act3: str = focused_activity()
    ok: bool = "FamilyHomeActivity" in act3 or "hometab" in act3.lower()
    logger.info(f"[UI] Vista en vivo cerrada (vía home explícito); foco ahora: {act3} (ok={ok})")
    return ok


def wait_for_enabled_node(
    selectors: Tuple[List[str], List[str], List[str]],
    timeout: float = 20.0,
    interval: float = 1.2,
    first_xml: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Espera a que el nodo exista Y esté habilitado (`enabled=true`).

    Medido en vivo (2026-12-13): al abrirse la pantalla de llamada, Tuya deja
    el botón verde con `enabled=false` y un spinner mientras negocia el canal
    de video. Android descarta los toques sobre un nodo deshabilitado, así que
    hay que esperar a que se habilite (~3 s) en vez de tocar a ciegas.
    El intervalo es 1,2 s (probado en vivo en todas las llamadas exitosas;
    a 0,8 s la app se trabó durante la negociación el 13:50 y el 13:56).
    `first_xml` reusa un dump ya hecho (chequeo ANR) como primer poll.
    """
    deadline: float = time.time() + timeout
    last_seen: str = ""
    pending_xml: Optional[str] = first_xml

    # Reuso rápido del dump inicial si ya viene habilitado.
    if pending_xml:
        _fast: Optional[Dict[str, Any]] = find_node(pending_xml, selectors)
        if _fast and _fast.get("enabled", True):
            return _fast

    # Fase captura (solo pantalla entrante): esperar el verde sin volcados;
    # al sugerirlo, UN dump confirma (el dump manda: si no está enabled, se sigue).
    if first_xml and "speaker_accept" in first_xml:
        pending_xml = None
        cap_deadline: float = min(deadline, time.time() + 15)
        last_cap: str = ""
        while time.time() < cap_deadline:
            st: str = _screencap_state()
            if st != last_cap and st != "unknown":
                logger.info(f"[UI] Captura sugiere: {st}; confirmando por dump si aplica...")
                last_cap = st
            if st == "incoming_enabled":
                xml_c: Optional[str] = ui_dump(timeout=4.0)
                node_c: Optional[Dict[str, Any]] = find_node(xml_c, selectors) if xml_c else None
                if node_c and node_c.get("enabled", True):
                    if last_seen:
                        logger.info(f"[UI] {node_c['id'] or '—'} habilitado; listo para tocar.")
                    return node_c
                if node_c and node_c["id"] != last_seen:
                    last_seen = node_c["id"]
                    logger.info(f"[UI] {node_c['id'] or '—'} presente pero deshabilitado (spinner); esperando...")
            time.sleep(0.5)

    while time.time() < deadline:
        xml: Optional[str] = pending_xml if pending_xml is not None else ui_dump(timeout=4.0)
        pending_xml = None
        if xml:
            node: Optional[Dict[str, Any]] = find_node(xml, selectors)
            if node:
                if node.get("enabled", True):
                    if last_seen:
                        logger.info(f"[UI] {node['id'] or '—'} habilitado; listo para tocar.")
                    return node
                if node["id"] != last_seen:
                    last_seen = node["id"]
                    logger.info(f"[UI] {node['id'] or '—'} presente pero deshabilitado (spinner); esperando...")
        time.sleep(interval)
    if last_seen:
        logger.warning(f"[UI] {last_seen} no se habilitó en {timeout:.0f}s.")
    return None


def wait_for_connection(timeout: float = 50.0, interval: float = 1.2) -> bool:
    """Espera a que la llamada quede conectada (timer + barra de intercomunicador).

    La espera se monitorea por captura de pantalla (liviana, sin recorrer la
    UI de la app); UI Automator confirma UNA vez que la captura sugiere
    "conectado", y como respaldo cada ~5 s (máx. 5 volcados). Las trabas de
    Tuya durante la negociación correlacionan con la cantidad de volcados en
    esa ventana (≤5 siempre conectó; ≥7 siempre se trabó, en todas las
    versiones). Dos volcados vacíos seguidos = probable trabamiento: se
    intenta recuperar del ANR en vez de quemar los 50 s.
    """
    deadline: float = time.time() + timeout
    last_dump: float = 0.0
    dumps: int = 0
    empty_dumps: int = 0
    last_cap: str = ""

    def _eval_xml(xml: Optional[str]) -> Optional[bool]:
        """True=conectado, False=abortar, None=seguir esperando."""
        nonlocal empty_dumps
        if not xml:
            empty_dumps += 1
            if empty_dumps >= 2:
                logger.warning("[UI] Dos volcados vacíos seguidos: posible app trabada durante la negociación.")
                if recover_from_anr("sin volcados durante la conexión"):
                    return False
                empty_dumps = 0
            return None
        empty_dumps = 0
        if any(k in xml for k in ("tv_call_timer", "fl_single_talk", "ll_single_talk_button")):
            return True
        if "Tiempo de llamada agotado" in xml or "tv_hangup_status" in xml:
            logger.warning("[UI] La llamada se cortó antes de conectar.")
            return False
        if anr_dialog_present(xml):
            recover_from_anr("durante la conexión")
            return False
        return None

    while time.time() < deadline:
        if not call_screen_visible():
            if recover_from_anr("sin pantalla de llamada"):
                return False
            logger.warning("[UI] La pantalla de llamada ya no está visible.")
            return False
        cap_state: str = _screencap_state()
        if cap_state != last_cap and cap_state == "connected":
            logger.info("[UI] Captura sugiere conectado; confirmando por dump...")
        last_cap = cap_state
        now: float = time.time()
        if cap_state == "connected":
            last_dump = now
            dumps += 1
            verdict: Optional[bool] = _eval_xml(ui_dump(timeout=4.0))
            if verdict is not None:
                return verdict
        elif (now - last_dump) >= 5.0 and dumps < 5:
            last_dump = now
            dumps += 1
            verdict = _eval_xml(ui_dump(timeout=4.0))
            if verdict is not None:
                return verdict
        time.sleep(interval)
    return False


def answer_doorbell() -> bool:
    """Atiende la llamada esperando a que el botón esté realmente habilitado."""
    ensure_screen_awake()

    # 0) Un solo dump inicial: sirve de chequeo ANR y de primer poll de
    #    enabled (antes eran dos volcados seguidos: ~2 s regalados).
    first_xml: Optional[str] = ui_dump(timeout=4.0)
    if first_xml and anr_dialog_present(first_xml):
        recover_from_anr("antes de atender")
        logger.warning("[UI] Había un ANR; se descarta esta llamada.")
        return False

    # 1) Pantalla de llamada: el botón verde aparece deshabilitado y recién se
    #    habilita cuando Tuya negocia el canal (~3 s medidos en vivo).
    node: Optional[Dict[str, Any]] = wait_for_enabled_node(ANSWER_SELECTORS, timeout=20.0, first_xml=first_xml)
    if node is None and LAST_UI_XML and any(k in LAST_UI_XML for k in ("tv_call_timer", "fl_single_talk")):
        logger.info("[UI] La llamada ya estaba conectada; no se toca nada.")
        return True
    if node:
        logger.info("[UI] Nodo 'Atender' habilitado en la pantalla de llamada.")
        # Se reutiliza el último dump: un volcado extra aquí puede colgar la app.
        save_ui_diagnostics("answer_ok", LAST_UI_XML, f"id={node['id']} bounds={node['bounds']}")
        tap_node(node)
        return True

    # 1b) Si tras esperar no hay botón, puede ser un ANR (app congelada).
    if recover_from_anr("al esperar el botón de atender"):
        return False

    # 2) App en segundo plano: la llamada puede quedar sólo en la notificación.
    logger.info("[UI] Sin pantalla de llamada; abriendo panel de notificaciones...")
    expand_notifications()
    time.sleep(1.2)
    node = wait_for_enabled_node(ANSWER_SELECTORS, timeout=8.0)
    if node:
        logger.info("[UI] Nodo 'Atender' habilitado en la notificación.")
        tap_node(node)
        time.sleep(0.5)
        collapse_notifications()
        return True

    # 2b) Fila de la notificación: tocar dentro de la fila (nunca los toggles).
    xml: Optional[str] = ui_dump()
    row: Optional[Dict[str, Any]] = find_node(xml, RING_ROW_SELECTORS) if xml else None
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

    save_ui_diagnostics("answer_failed", xml, "Sin pantalla de llamada ni notificación habilitada.")
    collapse_notifications()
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


def _anr_recovery_after_tap(reason: str) -> None:
    """Revisa si apareció el diálogo ANR DESPUÉS de un tap de colgar.

    En vivo (2026-12-13, 11:54): el tap de colgar quedó bloqueado contra la
    app ya colgada y Android mostró el ANR recién ~5 s después del tap,
    cuando el monitor ya había declarado la llamada cerrada y entró en
    cooldown dejando el diálogo tapando todo. Por eso el chequeo va
    después del tap, no sólo antes.
    """
    time.sleep(0.8)
    post_xml: Optional[str] = ui_dump(timeout=2.0, attempts=1)
    if post_xml is None or anr_dialog_present(post_xml):
        # Dump vacío tras el tap = probable wedge (el ANR aparece ~5 s
        # después del input bloqueado): intentar recuperar igual.
        recover_from_anr(reason)


_HANGUP_NOTIFIED: bool = False


def _notify_hangup_early() -> None:
    """Avisa el colgado APENAS sale el tap de colgar (pregunta a los ~2 s).

    Antes el aviso salía tras el chequeo ANR post-tap (sleep 0,8 + volcado
    de ~4 s) + sleep 1 + cleanup: medido en vivo 6,5 s entre el tap y la
    pregunta (2026-12-16 20:47:36,2 -> 20:47:42,7). Con el presupuesto de
    vigilia del timbre (~95-100 s desde el toque) esos segundos cuentan.
    El dedupe del core (10 s) cubre cualquier doble llegada; el flag
    evita re-emitir desde el mismo flujo.
    """
    global _HANGUP_NOTIFIED
    if _HANGUP_NOTIFIED:
        return
    _HANGUP_NOTIFIED = True
    logger.info("📡 Notificando colgado a la interfaz (apenas sale el tap)...")
    api_notify("command", {"name": "doorbell-hangup", "payload": {}})
    print(json.dumps({"type": "event", "name": "doorbell-hangup", "payload": {}}), flush=True)


def hang_up_doorbell(notify_early: bool = False) -> bool:
    """Cuelga la llamada tocando el nodo 'Colgar' (con fallbacks).

    Con notify_early, avisa a la UI apenas sale el tap (antes de los
    chequeos ANR posteriores) para que la pregunta de cierre salga a ~2 s.
    """
    ensure_screen_awake()

    # Vista en vivo (no llamada): salir de la página del dispositivo al home.
    if "TRCTSmartCameraPanelActivity" in focused_activity():
        logger.info("[UI] Colgar desde vista en vivo: saliendo al home sin buscar nodo de llamada.")
        return close_liveview()

    # 0) ANR: si el último dump es reciente y sin diálogo ANR, se saltea el
    #    volcado extra (el post-chequeo tras el tap cubre un ANR posterior).
    fresh_last: bool = (
        bool(LAST_UI_XML)
        and (time.time() - LAST_UI_XML_TS) < 15
        and not anr_dialog_present(LAST_UI_XML)
    )
    if not fresh_last and recover_from_anr("al colgar"):
        logger.warning("[UI] La llamada quedó cerrada junto con la app colgada.")
        return True

    # 1) Nodo desde el último dump conocido (layout estable en llamada):
    #    ahorra los ~7 s de volcados/revelado con los controles ya ocultos.
    if LAST_UI_XML:
        fast_node: Optional[Dict[str, Any]] = find_node(LAST_UI_XML, HANGUP_SELECTORS)
        if fast_node:
            logger.info(f"[UI] Nodo 'Colgar' del último dump (id={fast_node['id'] or '—'}).")
            tap_node(fast_node)
            if notify_early:
                _notify_hangup_early()
            _anr_recovery_after_tap("tras colgar")
            return True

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
                if notify_early:
                    _notify_hangup_early()
                _anr_recovery_after_tap("tras colgar")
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
                if notify_early:
                    _notify_hangup_early()
                time.sleep(0.5)
                collapse_notifications()
                _anr_recovery_after_tap("tras colgar (notificación)")
                return True

    save_ui_diagnostics("hangup_failed", xml, "No se encontró el nodo 'Colgar'.")
    collapse_notifications()

    # 3) Respaldo proporcional SEGURO: en llamada conectada tv_doorbell_close
    #    está en [15,723][69,777] -> (0.09, 0.91). No se usa el centro de la
    #    barra porque ahí está el PTT (un tap ahí hablaría al visitante).
    logger.warning("[UI] Sin nodo 'Colgar'; tap de respaldo proporcional (0.09, 0.91).")
    tap_screen(0.09, 0.91)
    if notify_early:
        _notify_hangup_early()
    _anr_recovery_after_tap("tras colgar (respaldo)")
    return False


def wait_for_call_end(timeout: float = 2.5, interval: float = 0.8) -> bool:
    """Espera a que la pantalla de llamada desaparezca tras colgar.

    Tope corto (2,5 s): si Tuya tarda en cerrar la actividad, no se quema el
    timeout entero demorando el aviso a la UI; la guarda de flanco de subida
    ya evita re-atender esta misma llamada. El chequeo ANR al vencer solo
    corre si el último dump trae el diálogo (sin volcado nuevo).
    """
    deadline: float = time.time() + timeout
    while time.time() < deadline:
        if not call_screen_visible():
            return True
        time.sleep(interval)
    if call_screen_visible() and LAST_UI_XML and anr_dialog_present(LAST_UI_XML):
        recover_from_anr("la pantalla de llamada no cerró")
    return not call_screen_visible()


def cleanup_tuya() -> None:
    """Cierra la llamada SIN force-stop y deja Tuya EN PRIMER PLANO.

    Un `am force-stop` deja el paquete en stopped=true: Android no entrega
    push a apps detenidas y el próximo timbre nunca llega a Waydroid. Y enviar
    HOME la manda a background: Android la marca idle, no publica notificación
    y el botón de atender queda deshabilitado. Solo BACK para cerrar la
    actividad de llamada y, si hace falta, traer la app al frente.
    """
    try:
        collapse_notifications()
        act: str = focused_activity()
        if CALL_ACTIVITY_HINT.lower() in act.lower():
            adb(["shell", "input", "keyevent", "KEYCODE_BACK"], timeout=4)
            time.sleep(0.5)
        ensure_tuya_running()
    except Exception:
        pass


def ring_answer_flow() -> None:
    """Flujo completo por nodos: atender → esperar conexión → PTT + voz → colgar."""
    global _HANGUP_NOTIFIED
    _HANGUP_NOTIFIED = False
    answered: bool = answer_doorbell()
    if not answered:
        logger.error("❌ No se pudo atender: el botón nunca se habilitó.")
        save_ui_diagnostics("answer_failed_final", LAST_UI_XML, "botón deshabilitado o sin pantalla")
        cleanup_tuya()
        # Cerrar el panel de la UI también en este camino: sin el evento, el
        # overlay de "Iniciando Enlace..." queda abierto para siempre
        # (real 2026-12-13, 11:55: panel trabado tras recuperarse de un ANR).
        api_notify("command", {"name": "doorbell-hangup", "payload": {}})
        print(json.dumps({"type": "event", "name": "doorbell-hangup", "payload": {}}), flush=True)
        return

    if not wait_for_connection(timeout=50.0):
        logger.error("❌ La llamada no llegó a conectarse; colgando.")
        save_ui_diagnostics("connection_failed", LAST_UI_XML, "Sin timer/PTT tras 50s de negociación.")
        # Avisar a la UI ANTES de colgar: el panel muestra el motivo honesto
        # (sin video en vivo) en vez de una pantalla muda (real 12:22: la
        # negociación venció a los 25s con "Llamando en progreso..." y el
        # usuario creyó que el stream de Fina estaba roto).
        api_notify("command", {"name": "doorbell-connection-failed", "payload": {}})
        print(json.dumps({"type": "event", "name": "doorbell-connection-failed", "payload": {}}), flush=True)
        hang_up_doorbell(notify_early=True)
        cleanup_tuya()
        if not _HANGUP_NOTIFIED:
            api_notify("command", {"name": "doorbell-hangup", "payload": {}})
            print(json.dumps({"type": "event", "name": "doorbell-hangup", "payload": {}}), flush=True)
        return

    logger.info("📞 Llamada conectada. Buscando el intercomunicador (PTT)...")

    h: int = int(time.strftime("%H"))
    saludo: str = "buenos días" if 6 <= h < 12 else "buenas tardes" if 12 <= h < 20 else "buenas noches"
    mensaje: str = f"{saludo}. En unos segundos serás atendido. Gracias."
    logger.info(f"🗣️ Fina: '{mensaje}'")

    # Sintetizar DESPUÉS de conectar (en serie): con el hilo de síntesis
    # durante la negociación la app se trabó dos veces seguidas (13:50 y
    # 13:56, piper a plena CPU mientras Tuya abre el canal de media).
    # En serie suma ~1,4 s, pero es el patrón probado (12:46/13:05/13:26).
    wav_path: Optional[str] = synthesize_doorbell_voice(mensaje)

    # PTT desde el dump que detectó la conexión (sin volcado nuevo), solo si
    # es muy reciente: los controles se ocultan solos a los pocos segundos y
    # un DOWN sobre la zona oculta sería solo un toque de revelado. Si el
    # dump ya es viejo, se busca con wait_for_node como antes.
    ptt_node: Optional[Dict[str, Any]] = None
    if LAST_UI_XML and (time.time() - LAST_UI_XML_TS) < 2.5:
        ptt_node = find_node(LAST_UI_XML, PTT_SELECTORS)
    if ptt_node:
        logger.info(f"[UI] PTT del último dump: id={ptt_node['id'] or '—'} bounds={ptt_node['bounds']}")
    if not ptt_node:
        ptt_node = wait_for_node(PTT_SELECTORS, timeout=8.0)
    if not ptt_node:
        # La barra de llamada se oculta sola: revelarla y reintentar.
        tap_screen(0.5, 0.5)
        time.sleep(0.8)
        ptt_node = wait_for_node(PTT_SELECTORS, timeout=5.0)

    if not ptt_node:
        logger.warning("[UI] Sin nodo PTT: se omite la voz (no se toca a ciegas).")
        save_ui_diagnostics("ptt_failed", ui_dump(), "No se encontró fl_single_talk.")
        _remove_wav(wav_path)
    else:
        logger.info(f"[UI] PTT encontrado: id={ptt_node['id'] or '—'} bounds={ptt_node['bounds']}")
        route_virtual_mic()
        token: Optional[Dict[str, Any]] = start_press(ptt_node)
        if token:
            # Asentar el micrófono de Tuya (~0,7 s) y DEVOLVER la fuente de
            # captura antes de reproducir: el stream ya nació enlazado al
            # sink virtual al presionar, y el bucle de escucha de Fina vuelve
            # a su micrófono real. Sin esto pasaban dos cosas (real 13:26):
            # el visitante perdía el arranque de la frase (canal recién
            # abierto) y Fina se auto-escuchaba vía FinaVoice.monitor
            # ("Intente de nuevo").
            time.sleep(0.7)
            restore_default_source()
            api_notify("state", {"status": "speaking", "process": mensaje})
            try:
                played: bool = bool(wav_path) and play_to_virtual_sink(wav_path or "")
                if not played:
                    # Fallback degradado: utils.speak (async, aplay a parlantes)
                    # no garantiza nada; se mantiene el PTT presionado una
                    # espera larga para que al menos parte de la frase salga.
                    logger.warning("[UI] Sin reproducción al sink virtual; fallback utils con espera larga.")
                    os.environ["PULSE_SINK"] = VIRTUAL_SINK_NAME
                    try:
                        speak_local(mensaje)
                    except Exception:
                        pass
                    finally:
                        os.environ.pop("PULSE_SINK", None)
                    time.sleep(7)
            finally:
                end_press(token)
                restore_default_source()
                _remove_wav(wav_path)
        else:
            _remove_wav(wav_path)

    logger.info("⏳ Manteniendo la llamada 3s para escuchar al visitante...")
    time.sleep(3)

    logger.info("🔴 Finalizando llamada...")
    hang_up_doorbell(notify_early=True)

    logger.info("🧹 Cerrando llamada y dejando Tuya en primer plano...")
    time.sleep(1)
    cleanup_tuya()
    if not wait_for_call_end():
        logger.warning("⚠️ La pantalla de llamada sigue visible tras colgar; se ignora hasta que cierre.")

    logger.info("📡 Notificando colgado a la interfaz...")
    if not _HANGUP_NOTIFIED:
        api_notify("command", {"name": "doorbell-hangup", "payload": {}})
        print(json.dumps({"type": "event", "name": "doorbell-hangup", "payload": {}}), flush=True)
    logger.info("✅ Ciclo de timbre completado exitosamente.")


_PREV_DEFAULT_SOURCE: Optional[str] = None


def route_virtual_mic() -> bool:
    """Deja FinaVoice.monitor como fuente de captura por defecto (rápido).

    Medido en vivo (dos llamadas): el stream de captura de Waydroid nunca
    aparece con ese nombre en source-outputs antes del PTT, y cazarlo quemaba
    ~3 s por llamada. Cambiar la fuente por defecto ANTES del DOWN funciona
    2/2: Tuya abre el micrófono al presionar y captura desde ahí. Se restaura
    la anterior con `restore_default_source()` al soltar.
    """
    global _PREV_DEFAULT_SOURCE
    try:
        prev: str = subprocess.run(
            ["pactl", "get-default-source"], capture_output=True, text=True, timeout=4
        ).stdout.strip()
        if prev and VIRTUAL_SINK_NAME in prev:
            logger.info("[UI] La fuente de captura ya es el sink virtual.")
            return True
        if prev:
            _PREV_DEFAULT_SOURCE = prev
        subprocess.run(
            ["pactl", "set-default-source", f"{VIRTUAL_SINK_NAME}.monitor"],
            capture_output=True, timeout=4,
        )
        logger.info(f"[UI] Fuente de captura -> {VIRTUAL_SINK_NAME}.monitor (antes: {prev or 'desconocida'}).")
        return True
    except Exception as e:
        logger.warning(f"[UI] No se pudo cambiar la fuente por defecto: {e}")
        return False


def restore_default_source() -> None:
    """Restaura la fuente de captura previa al fallback de route_virtual_mic()."""
    global _PREV_DEFAULT_SOURCE
    if _PREV_DEFAULT_SOURCE:
        try:
            subprocess.run(
                ["pactl", "set-default-source", _PREV_DEFAULT_SOURCE],
                capture_output=True, timeout=4,
            )
            logger.info(f"[UI] Fuente de captura restaurada: {_PREV_DEFAULT_SOURCE}")
        except Exception:
            pass
        _PREV_DEFAULT_SOURCE = None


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
    """Asegura el runtime (ADB físico o Waydroid+Weston) de forma robusta."""
    global WAYDROID_ADB_DEFAULT
    rt_info: Dict[str, Any] = {}
    if _runtime is not None:
        try:
            rt_info = _runtime.detect_runtime(force=True)
        except Exception:
            rt_info = {}

    # 1. Android físico por ADB: no requiere Weston ni Waydroid.
    if rt_info.get("state") == "ready" and rt_info.get("kind") == "adb_device":
        target: str = str(rt_info.get("adb_target") or "")
        if target:
            WAYDROID_ADB_DEFAULT = target
        if not (adb_device_ready(WAYDROID_ADB_DEFAULT) or reconnect_adb(WAYDROID_ADB_DEFAULT)):
            logger.error("❌ Dispositivo Android físico no responde por ADB.")
            return False
        ensure_screen_awake()
        ensure_tuya_running()
        logger.info("✅ Runtime físico (ADB) activo. Sin Weston/Waydroid.")
        return True

    # 2. Waydroid ya activo y con app: reutilizar sin reiniciar nada.
    if rt_info.get("state") == "ready" and rt_info.get("kind") == "waydroid":
        target_w: str = str(rt_info.get("adb_target") or "")
        if target_w:
            WAYDROID_ADB_DEFAULT = target_w
        if adb_device_ready(WAYDROID_ADB_DEFAULT) or reconnect_adb(WAYDROID_ADB_DEFAULT):
            ensure_screen_awake()
            ensure_tuya_running()
            logger.info("✅ Waydroid ya activo con app Tuya. Reutilizando sin reinicios.")
            return True

    # 3. Sin runtime listo: en Seinen no se inicia Waydroid automáticamente.
    if _runtime is not None and not _runtime.allow_waydroid_autostart() and rt_info.get("state") != "ready":
        logger.warning("⚠️ Runtime no disponible y auto-arranque deshabilitado en este flavor.")
        return False

    get_waydroid_ip() # Refrescamos IP por si cambió o se activó tarde
    try:
        # 1. Chequeo de proceso vivo
        check_weston = subprocess.run("pgrep -f '[w]eston.*config'", shell=True, capture_output=True)

        # 2. Salud real de ADB (con reconexión limpia antes de declararlo muerto)
        adb_alive = adb_device_ready(WAYDROID_ADB_DEFAULT) or reconnect_adb()

        # REGLA DE ORO (bug real 2026-12-13): si Weston y ADB están sanos, NO
        # se reinicia nada. El reinicio de abajo mataba la sesión en pleno uso.
        if check_weston.returncode == 0 and adb_alive:
            logger.info("✅ Infraestructura activa (Weston + ADB). Sin reinicios.")
            ensure_screen_awake()
            ensure_tuya_running()
            return True

        if check_weston.returncode == 0 and not adb_alive:
            # Reinicio SUAVE: sólo el contenedor, sin tocar Weston.
            logger.warning("♻️ ADB caído con Weston sano: reinicio suave de Waydroid...")
            subprocess.run(["waydroid", "session", "stop"], capture_output=True, timeout=20)
            time.sleep(2)
            _env = os.environ.copy()
            _env.setdefault("WAYLAND_DISPLAY", "wayland-1")
            try:
                _ulog = open("/tmp/fina_waydroid_ui.log", "a", encoding="utf-8")
            except Exception:
                _ulog = subprocess.DEVNULL  # type: ignore
            subprocess.Popen(
                ["waydroid", "show-full-ui"], env=_env, stdout=_ulog,
                stderr=subprocess.STDOUT, start_new_session=True,
            )
            if wait_for_adb(WAYDROID_ADB_DEFAULT, timeout=180):
                ensure_screen_awake()
                ensure_tuya_running()
                return True
            logger.error("❌ Waydroid no volvió tras el reinicio suave.")

        logger.info("🚀 [INFRA] Sin Weston activo. Iniciando sistema Android...")
        # Limpieza sólo del contenedor y de weston que hayan quedado colgados.
        subprocess.run("waydroid session stop", shell=True, capture_output=True, timeout=5)
        subprocess.run("pkill -9 -f '[w]eston --'", shell=True, capture_output=True)
            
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
        ensure_screen_awake()
        ensure_tuya_running()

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

def streamer_process_alive() -> bool:
    """True si un intérprete Python está ejecutando `streamer.py`.

    `pgrep -f '[s]treamer.py'` también coincide con cualquier shell o `cp` que
    mencione el archivo (pasó en vivo: se creía vivo y no se relanzaba). Se
    inspecciona /proc y se exige que argv[0] sea un intérprete Python.
    """
    try:
        for entry in os.listdir("/proc"):
            if not entry.isdigit():
                continue
            try:
                with open(f"/proc/{entry}/cmdline", "rb") as fh:
                    argv: List[str] = [
                        part.decode("utf-8", "ignore") for part in fh.read().split(b"\0") if part
                    ]
            except Exception:
                continue
            if len(argv) < 2:
                continue
            if "python" not in os.path.basename(argv[0]).lower():
                continue
            if any(arg.endswith("streamer.py") for arg in argv[1:]):
                return True
    except Exception:
        pass
    return False


def monitor_loop() -> None:
    """Bucle principal de monitoreo reactivo"""
    logger.info("🚀 [AUTO-START] Iniciando vigilancia del Timbre M8...")

    if not runtime_available_or_allowed():
        logger.info("⏹ Monitor del timbre sin runtime (ADB físico o Waydroid). Saliendo limpio.")
        return

    logger.info("⏳ Esperando estabilización de sistema (5s)...")
    time.sleep(5)

    # 1. Asegurar Infraestructura DE INMEDIATO
    logger.info("🏗️ Verificando runtime del timbre (ADB físico / Waydroid)...")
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
    cached_online: bool = was_online
    last_trigger: float = 0.0
    prev_call_visible: bool = False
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
                        str_path = find_script("streamer.py")
                        if str_path and not streamer_process_alive():
                            logger.info("🎥 Streamer no detectado. Relanzando...")
                            try:
                                _slog2 = open(os.path.join(str(Path.home()), ".config", "Fina", "Logs", "streamer.log"), "a", encoding="utf-8")
                            except Exception:
                                _slog2 = subprocess.DEVNULL  # type: ignore
                            subprocess.Popen([sys.executable, str_path], stdout=_slog2, stderr=subprocess.STDOUT, start_new_session=True)

            # Tuya debe estar corriendo: en stopped=true no recibe push.
            if loop_count % 30 == 0:
                ensure_tuya_running()

            # Ping diagnóstico cada 3 loops: en cada vuelta estiraba el ciclo
            # de detección (la radio del timbre tarda en responder).
            if loop_count % 3 == 0:
                cached_online = is_device_online(doorbell_ip) if doorbell_ip else False
            current_online: bool = cached_online
            notif_ring: bool = False
            call_ring: bool = False
            notif_text: str = ""

            if loop_count % 2 == 0:
                if not notif_baseline_ready:
                    # Primer volcado válido: registrar todo como línea base (no dispara).
                    _, seen_notifs, notif_baseline_ready, _ = check_tuya_ring_notification(seen_notifs, notif_baseline_ready)
                elif (time.time() - started) >= STARTUP_GRACE:
                    notif_ring, seen_notifs, notif_baseline_ready, notif_text = check_tuya_ring_notification(seen_notifs, notif_baseline_ready)

            # Detección por pantalla de llamada: con Tuya en primer plano Android
            # entrega el full-screen intent y Tuya abre la actividad
            # NewDoorBellDirectCameraActivity en ~90 ms (medido en vivo
            # 2026-12-13), a veces SIN publicar notificación. Sin esta vía el
            # timbre se perdía. Sólo cuenta fuera del periodo de gracia.
            if (time.time() - started) >= STARTUP_GRACE:
                call_ring = call_screen_visible()

            # Sólo el FLANCO DE SUBIDA dispara: si la pantalla de llamada
            # queda abierta tras un flujo fallido (ej. ANR sin cerrar), el
            # cooldown de 60 s vencía y el monitor re-atendía la misma
            # llamada muerta (real 2026-12-13, 11:55:47). Un timbre nuevo
            # siempre abre la pantalla desde cero, así que genera flanco.
            call_ring_edge: bool = call_ring and not prev_call_visible
            prev_call_visible = call_ring

            ring_detected: bool = notif_ring or call_ring_edge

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

            if not current_online and not ring_detected and failures % 10 == 0 and doorbell_ip:
                logger.info(f"⏳ Vigilancia activa... {doorbell_ip} sigue offline (Check #{failures}); notificaciones Tuya activas.")

            if current_online or ring_detected:
                failures = 0
                now: float = time.time()
                # Una notificación NUEVA de Tuya o la pantalla de llamada abierta
                # disparan el aviso. El ping es diagnóstico.
                if ring_detected:
                    origen: str = "Notificación Tuya" if notif_ring else "pantalla de llamada"
                    logger.info(f"🔔 ¡TIMBRE ACTIVADO! ({origen})")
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
                            # Sin este evento el panel de la UI queda abierto.
                            api_notify("command", {"name": "doorbell-hangup", "payload": {}})
                            print(json.dumps({"type": "event", "name": "doorbell-hangup", "payload": {}}), flush=True)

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

    if mode in ("--ui-probe", "--hangup", "--liveview", "--liveview-close", "--trigger"):
        if not runtime_available_or_allowed():
            if mode == "--liveview":
                print(json.dumps({"type": "event", "name": "doorbell-liveview", "payload": {"ok": False, "detail": "runtime no disponible"}}), flush=True)
            logger.info("⏹ Modo del timbre sin runtime disponible. Saliendo limpio.")
            sys.exit(0)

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

    if mode == "--liveview":
        logger.info("🎥 [LIVEVIEW] Apertura de vista en vivo solicitada por voz...")
        get_waydroid_ip()
        try:
            subprocess.run(["adb", "connect", WAYDROID_ADB_DEFAULT], capture_output=True, timeout=5)  # type: ignore
        except Exception:
            pass
        _fail_msg: str = sys.argv[2] if len(sys.argv) > 2 else ""
        _ok: bool = liveview_doorbell(_fail_msg)
        print(json.dumps({"type": "event", "name": "doorbell-liveview", "payload": {"ok": _ok}}), flush=True)
        sys.exit(0 if _ok else 1)

    if mode == "--liveview-close":
        logger.info("🎥 [LIVEVIEW] Cierre de vista en vivo solicitado por voz...")
        get_waydroid_ip()
        try:
            subprocess.run(["adb", "connect", WAYDROID_ADB_DEFAULT], capture_output=True, timeout=5)  # type: ignore
        except Exception:
            pass
        _ok_close: bool = close_liveview()
        print(json.dumps({"type": "event", "name": "doorbell-liveview-close", "payload": {"ok": _ok_close}}), flush=True)
        sys.exit(0 if _ok_close else 1)

    if mode == "--trigger":
        logger.info("⚡ [TRIGGER] Activación manual solicitada desde la UI.")
        get_waydroid_ip()
        try:
            subprocess.run(["adb", "connect", WAYDROID_ADB_DEFAULT], capture_output=True, timeout=5)  # type: ignore
        except Exception:
            pass

        # Pedir el stream NUNCA debe reiniciar Android: mataría una llamada en
        # curso. Sólo se intenta recuperar si ADB no responde en absoluto.
        if not adb_device_ready(WAYDROID_ADB_DEFAULT) and not reconnect_adb():
            logger.warning("⚠️ ADB no responde; recuperación no destructiva...")
            ensure_infrastructure()

        logger.info("🖥️ Despertando pantalla para el stream...")
        ensure_screen_awake()
        ensure_tuya_running()

        # Notificar a la UI
        api_notify("state", {"process": "Stream en curso...".upper()})

        sys.exit(0)

    # Instancia única del monitor. `plugin_manager` lo lanza al iniciar Fina y
    # también puede haber uno lanzado a mano: dos monitores duplican la
    # respuesta y se pelean por los toques de la UI. Los modos --hangup,
    # --trigger y --ui-probe no toman el lock porque son ayudas puntuales.
    _lock_fh = None
    try:
        import fcntl
        _lock_fh = open("/tmp/fina_doorbell_monitor.lock", "w")
        fcntl.flock(_lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        logger.warning("⚠️ Ya hay un monitor del timbre activo. Saliendo para no duplicar.")
        sys.exit(0)
    except Exception:
        _lock_fh = None  # Sin flock disponible: se sigue igual que antes.

    try:
        monitor_loop()
    except KeyboardInterrupt:
        logger.info("⏹ Monitoreo detenido.")
    except Exception as fatal:
        logger.error(f"💥 Fatal: {fatal}")
        sys.exit(1)
