#!/usr/bin/env python3
import time
import subprocess
import os
import sys
import logging
import json
import re
import socket
import urllib.request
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
        match = re.search(r"IP:\s+([\d\.]+)", res.stdout)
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
            if pt and (now - (pt // 1000)) <= NOTIF_STATE_MAX_AGE:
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

def wait_for_adb(target: str, timeout: int = 60) -> bool:
    """Espera a que el dispositivo ADB esté listo"""
    start: float = time.time()
    while time.time() - start < timeout:
        try:
            subprocess.run(["adb", "connect", target], capture_output=True, timeout=5) # type: ignore
            res = subprocess.run(["adb", "devices"], capture_output=True, text=True, timeout=3) # type: ignore
            if target in res.stdout and "device" in res.stdout and "offline" not in res.stdout:
                return True
        except Exception:
            pass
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

def ensure_infrastructure() -> bool:
    """Asegura que Waydroid y Weston estén operativos de forma robusta"""
    get_waydroid_ip() # Refrescamos IP por si cambió o se activó tarde
    try:
        # 1. Chequeo de proceso vivo
        check_weston = subprocess.run("pgrep -f 'weston.*config'", shell=True, capture_output=True)
        
        # 2. Chequeo de ADB vivo (salud real del sistema)
        check_adb = subprocess.run(["adb", "-s", WAYDROID_ADB_DEFAULT, "shell", "getprop", "sys.boot_completed"], capture_output=True, timeout=3)
        adb_alive = (check_adb.returncode == 0)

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
            subprocess.Popen(
                ["bash", script_path], 
                env=env, 
                stdout=subprocess.DEVNULL, 
                stderr=subprocess.DEVNULL, 
                start_new_session=True,
                cwd=proj_root
            )
            
            if not wait_for_adb(WAYDROID_ADB_DEFAULT):
                logger.error("❌ Error: Waydroid no respondió.")
                return False

            time.sleep(5)
            # Desbloqueo y pre-calentamiento
            subprocess.run(["adb", "-s", WAYDROID_ADB_DEFAULT, "shell", "input", "keyevent", "224"], capture_output=True) # type: ignore
            subprocess.run(["adb", "-s", WAYDROID_ADB_DEFAULT, "shell", "wm", "dismiss-keyguard"], capture_output=True) # type: ignore
            subprocess.run(["adb", "-s", WAYDROID_ADB_DEFAULT, "shell", "am", "start", "-n", "com.tuya.smart/com.smart.ThingSplashActivity"], capture_output=True) # type: ignore
            time.sleep(5)
            subprocess.run(["adb", "-s", WAYDROID_ADB_DEFAULT, "shell", "input", "keyevent", "3"], capture_output=True) # type: ignore
            
            # Lanzar Streamer
            streamer_p: Optional[str] = find_script("streamer.py")
            if streamer_p:
                proj_root = find_project_root()
                subprocess.Popen(
                    [sys.executable, streamer_p], 
                    stdout=subprocess.DEVNULL, 
                    stderr=subprocess.DEVNULL, 
                    start_new_session=True,
                )
        else:
            # Si ya está vivo, dar una señal de vida (activar ventana con swipe despertador y volver)
            logger.info("✅ Infraestructura detectada activa. Re-activando visibilidad con despertar visual (ADB)...")
            # xdotool trae al frente, ADB hace el swipe pequeño (100px)
            subprocess.run("WID=$(xdotool search --class 'weston' | head -n 1); [ -n \"$WID\" ] && { xdotool windowmap \"$WID\" windowactivate \"$WID\" windowraise \"$WID\"; }", shell=True)
            time.sleep(1.0) # Esperar a que Weston tome foco
            subprocess.run(["adb", "-s", WAYDROID_ADB_DEFAULT, "shell", "input", "swipe", "300", "410", "200", "410", "300"], capture_output=True)
            time.sleep(2.0)
            subprocess.run("WID=$(xdotool search --class 'weston' | head -n 1); [ -n \"$WID\" ] && xdotool windowunmap \"$WID\"", shell=True)
            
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

def list_ring_notifications(raw: str) -> Dict[str, Tuple[int, str]]:
    """Devuelve {id: (postTime_ms, texto)} de notificaciones de timbre activas."""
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
        time_match = re.search(r"postTime=(\d+)", block)
        post_time: int = int(time_match.group(1)) if time_match else 0
        notif_id: str = f"{key_match.group(1) if key_match else 'tuya'}:{post_time}"
        found[notif_id] = (post_time, text.strip())
    return found

def check_tuya_ring_notification(
    seen: Dict[str, int], baseline_ready: bool
) -> Tuple[bool, Dict[str, int], bool, str]:
    """Detecta un toque nuevo de Tuya evitando notificaciones previas o de servicio.

    La primera lectura válida se usa como línea base (nunca dispara), y solo una
    notificación nueva con postTime fresco se considera un toque real.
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
        if not post_time or (now_ms - post_time) > RING_FRESH_MS:
            continue
        ring = True
        matched_text = notif_text
        break

    previous_len = len(seen)
    for notif_id, (post_time, _) in found.items():
        seen[notif_id] = post_time
    if len(seen) != previous_len:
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
    loop_count: int = 0
    started: float = time.time()
    seen_notifs: Dict[str, int] = load_seen_notifications()
    notif_baseline_ready: bool = False
    last_mac_resolve: float = 0.0

    while True:
        try:
            loop_count += 1
            # Auto-Heal Streamer
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.settimeout(0.2)
                if s.connect_ex(('127.0.0.1', 8555)) != 0:
                    str_path = find_script("streamer.py")
                    if str_path:
                        subprocess.Popen([sys.executable, str_path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)

            current_online: bool = is_device_online(doorbell_ip) if doorbell_ip else False
            notif_ring: bool = False
            notif_text: str = ""

            if not current_online and loop_count % 2 == 0:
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
                        speak_local("Alguien toca el timbre.")
                        api_notify("command", {"name": "doorbell-ring", "payload": {}})
                        print(json.dumps({"type": "event", "name": "doorbell-ring", "payload": {}}), flush=True)

                        # Atender vía Waydroid
                        subprocess.run(["adb", "connect", WAYDROID_ADB_DEFAULT], capture_output=True, timeout=5) # type: ignore
                        # 🟢 MOSTRAR (3 Segundos) para identificación visual + Swipe largo (despertador)
                        logger.info("🖥️ Trayendo stream al frente (3s) con despertar visual...")
                        # Unificamos todo en una secuencia para precisión total (ADB Swipe)
                        subprocess.run("WID=$(xdotool search --class 'weston' | head -n 1); [ -n \"$WID\" ] && { xdotool windowmap \"$WID\" windowactivate \"$WID\" windowraise \"$WID\"; }", shell=True)
                        time.sleep(1.0)
                        subprocess.run(["adb", "-s", WAYDROID_ADB_DEFAULT, "shell", "input", "swipe", "300", "410", "200", "410", "300"], capture_output=True)
                        time.sleep(2.0)
                        subprocess.run("WID=$(xdotool search --class 'weston' | head -n 1); [ -n \"$WID\" ] && xdotool windowunmap \"$WID\"", shell=True)
                        
                        # Simular atención
                        time.sleep(2)
                        for _ in range(2):
                            subprocess.run(["adb", "-s", WAYDROID_ADB_DEFAULT, "shell", "input", "tap", "325", "157"], capture_output=True) # type: ignore
                            time.sleep(1)
                        
                        # Comunicación (TTS)
                        # A. PTT (Presionar para hablar)
                        ptt_process = None
                        try:
                            # Iniciar PTT (Swipe largo para mantener presionado)
                            ptt_process = subprocess.Popen(["adb", "-s", WAYDROID_ADB_DEFAULT, "shell", "input", "swipe", "228", "643", "228", "643", "10000"])
                            time.sleep(1.5) # Margen para que Android abra el micro
                            
                            # Enrutamiento de audio (Intento rápido)
                            try:
                                virtual_source = subprocess.check_output("LC_ALL=C pactl list short sources | grep 'FinaVoice.monitor' | cut -f1", shell=True).decode().strip()
                                output = subprocess.check_output("LC_ALL=C pactl list source-outputs", shell=True).decode()
                                waydroid_id = None
                                if "Waydroid" in output:
                                    for b in re.split(r"(?:Source Output|Salida de fuente) #", output):
                                        if "Waydroid" in b:
                                            waydroid_id = b.split("\n")[0].strip()
                                            break
                                if waydroid_id and virtual_source:
                                    subprocess.run(f"pactl move-source-output {waydroid_id} {virtual_source}", shell=True)
                            except Exception: pass
                        except Exception as e:
                            logger.warning(f"⚠️ Error iniciando PTT: {e}")

                        # B. HABLAR (La frase de Fina)
                        h = int(time.strftime("%H"))
                        saludo = "buenos días" if 6 <= h < 12 else "buenas tardes" if 12 <= h < 20 else "buenas noches"
                        mensaje = f"{saludo}. En unos segundos serás atendido. Gracias."
                        
                        logger.info(f"🗣️ Fina: '{mensaje}'")
                        
                        api_notify("state", {"status": "speaking", "process": mensaje})

                        # TTS Real
                        os.environ["PULSE_SINK"] = VIRTUAL_SINK_NAME
                        try: speak_local(mensaje)
                        except Exception: pass
                        finally:
                            os.environ.pop("PULSE_SINK", None)
                        
                        # C. FINALIZAR VOZ
                        time.sleep(1.0) # Buffer
                        if ptt_process: ptt_process.terminate()
                        logger.info("👆 PTT Soltado.")

                        # 8. ESPERAR Y COLGAR
                        logger.info("⏳ Esperando 20s para estabilizar y luego colgar...")
                        time.sleep(20)

                        # 6. COLGAR Y CERRAR (SIEMPRE se ejecuta)
                        logger.info("🔴 Finalizando llamada...")
                        # 1. Toque en el centro para despertar los controles de Tuya
                        subprocess.run(["adb", "-s", WAYDROID_ADB_DEFAULT, "shell", "input", "tap", "300", "400"], capture_output=True) # type: ignore
                        time.sleep(0.5)
                        # 2. Toque en el botón ROJO de colgar (Abajo a la derecha)
                        subprocess.run(["adb", "-s", WAYDROID_ADB_DEFAULT, "shell", "input", "tap", "360", "760"], capture_output=True) # type: ignore
                        
                        logger.info("🧹 Limpiando Waydroid (Kill App + Home)...")
                        time.sleep(1) # Pequeña pausa para que procese el colgado
                        subprocess.run(["adb", "-s", WAYDROID_ADB_DEFAULT, "shell", "am", "force-stop", "com.tuya.smart"], capture_output=True) # type: ignore
                        subprocess.run(["adb", "-s", WAYDROID_ADB_DEFAULT, "shell", "input", "keyevent", "KEYCODE_HOME"], capture_output=True) # type: ignore
                        
                        # Notificar Cierre a Fina (API + Stdout)
                        logger.info("📡 Notificando colgado a la interfaz...")
                        api_notify("command", {"name": "doorbell-hangup", "payload": {}})
                        print(json.dumps({"type": "event", "name": "doorbell-hangup", "payload": {}}), flush=True)
                        logger.info("✅ Ciclo de timbre completado exitosamente.")
                        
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
    if len(sys.argv) > 1 and sys.argv[1] == "--trigger":
        logger.info("⚡ [TRIGGER] Activación manual solicitada desde la UI.")
        
        # Solo lanzar infra si realmente no existe (Check flexible)
        check_proc = subprocess.run("pgrep -f 'weston.*config'", shell=True, capture_output=True)
        if check_proc.returncode != 0:
            logger.info("⚠️ Infraestructura no detectada. Activando proactivamente...")
            ensure_infrastructure()
        
        # 🟢 TRAER AL FRENTE (3 Segundos) + Swipe largo (despierta el stream)
        logger.info("🖥️ Mostrando stream al frente (3s) con despertar visual...")
        # 🟢 TRAER AL FRENTE (3 Segundos) + Swipe pequeño vía ADB
        logger.info("🖥️ Mostrando stream al frente (3s) con despertar visual (ADB)...")
        subprocess.run("WID=$(xdotool search --class 'weston' | head -n 1); [ -n \"$WID\" ] && { xdotool windowmap \"$WID\" windowactivate \"$WID\" windowraise \"$WID\"; }", shell=True) 
        time.sleep(1.0)
        subprocess.run(["adb", "-s", WAYDROID_ADB_DEFAULT, "shell", "input", "swipe", "300", "410", "200", "410", "300"], capture_output=True)
        time.sleep(2.0)
        subprocess.run("WID=$(xdotool search --class 'weston' | head -n 1); [ -n \"$WID\" ] && xdotool windowunmap \"$WID\"", shell=True)
        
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
