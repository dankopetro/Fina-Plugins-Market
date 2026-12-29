#!/usr/bin/env python3
import http.server
import socketserver
import subprocess
import os
import time
import sys
import threading
import re
from typing import Optional, Any, List, Dict, Tuple, cast

HTTP_PORT: int = 8555
WAYDROID_ADB_DEFAULT: str = "192.168.240.112:5555"

_HERE: str = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)
try:
    import waydroid_runtime as _runtime
except Exception:
    _runtime = None  # type: ignore


def get_waydroid_ip() -> str:
    """Detecta el target ADB del runtime (Android físico o Waydroid)."""
    global WAYDROID_ADB_DEFAULT
    if _runtime is not None:
        try:
            target: str = _runtime.resolve_adb_target()
            if target:
                WAYDROID_ADB_DEFAULT = target
                return target
        except Exception:
            pass
    try:
        # Usamos check_output para capturar salida de forma segura
        status_out: str = subprocess.check_output(["waydroid", "status"], text=True, timeout=5) # type: ignore
        # Regex corregida para detectar IPs de 4 segmentos en redes privadas
        ip_match = re.search(r"IP address:\s+((?:192\.168|172\.[1-3][0-9])\.\d+\.\d+|10\.\d+\.\d+\.\d+)", status_out)
        if ip_match:
            WAYDROID_ADB_DEFAULT = f"{ip_match.group(1)}:5555"
            return WAYDROID_ADB_DEFAULT
    except Exception:
        pass
    return WAYDROID_ADB_DEFAULT

# --- BUFFER GLOBAL DE VIDEO ---
_current_frame: Optional[bytes] = None
_frame_lock: threading.Lock = threading.Lock()
_capture_active: bool = True
_last_request_time: float = time.time()

def watchdog_routine() -> None:
    """Monitorea inactividad para liberar recursos del sistema"""
    print("⏲️ [Watchdog] Vigilante de recursos activo.")
    while True:
        inactive_seconds: float = time.time() - _last_request_time
        if inactive_seconds > 1800: # 30 min sin clientes
            print(f"💤 [Streamer] Inactivo por {int(inactive_seconds)}s. Liberando servicios.")
            # Matar procesos hijos (ffmpeg/adb)
            subprocess.run(["pkill", "-P", str(os.getpid())], capture_output=True) # type: ignore
            os._exit(0)
        time.sleep(30)

def reap_device_screenrecord(target_adb: str) -> None:
    """Corta `screenrecord` huérfanos del dispositivo antes de un nuevo flujo.

    Ejecutar `exec-out screenrecord` en bucle dejaba capturadores vivos en
    Android cuando el flujo se cortaba (cliente ADB muerto, captura viva).
    Se envía SIGINT para que screenrecord cierre ordenadamente.
    """
    try:
        subprocess.run(
            ["adb", "-s", target_adb, "shell", "pkill", "-2", "screenrecord"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=4,
        )
    except Exception:
        pass


def capture_worker() -> None:
    """Captura continua de pantalla Android vía ADB + FFMPEG"""
    global _current_frame
    print("🔁 [Capture] Iniciando motor de video MJPEG...", flush=True)
    
    quick_fails: int = 0
    while _capture_active:
        target_adb: str = get_waydroid_ip()
        started: float = time.time()

        # Limpieza previa: si quedó un screenrecord de un flujo anterior, se
        # corta en el dispositivo antes de abrir el nuevo (evita huérfanos).
        reap_device_screenrecord(target_adb)
        
        # ADB screenrecord a pipe
        # Resolución nativa del display (450x820) @1.5Mbps, sin upscale en el
        # panel. La bajada a 320x576/500k (feb) era por latencia/estabilidad
        # del encoder; se mide CPU con la llamada en curso tras el cambio.
        cmd_adb: List[str] = [
            "adb", "-s", target_adb, "exec-out", "screenrecord",
            "--output-format=h264", "--size", "450x820", "--bit-rate", "1500000",
            "--time-limit", "180", "-"
        ]
        
        # FFMPEG a MJPEG
        cmd_ffmpeg: List[str] = [
            "ffmpeg", "-hide_banner", "-loglevel", "error",
            "-f", "h264", "-r", "15", "-i", "pipe:0",
            "-an", "-c:v", "mjpeg", "-f", "mpjpeg", 
            "-r", "15", "-boundary_tag", "frame", "-q:v", "14", "pipe:1"
        ]

        adb_p: Any = None 
        ffmpeg_p: Any = None

        try:
            adb_p = subprocess.Popen(cmd_adb, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            if adb_p.stdout is None:
                raise RuntimeError("adb exec-out sin stdout")
                
            ffmpeg_p = subprocess.Popen(cmd_ffmpeg, stdin=adb_p.stdout, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            if ffmpeg_p.stdout is None:
                raise RuntimeError("ffmpeg sin stdout")
            
            boundary: bytes = b'--frame\r\n'
            buffer: bytearray = bytearray() # type: ignore
            
            while _capture_active:
                chunk: bytes = ffmpeg_p.stdout.read(8192) # type: ignore
                if not chunk: break
                
                buffer.extend(chunk)
                
                while True:
                    start: int = buffer.find(boundary)
                    if start == -1: break
                    
                    next_pos: int = buffer.find(boundary, start + len(boundary))
                    if next_pos == -1: break
                    
                    part: bytes = bytes(buffer[start:next_pos]) # type: ignore
                    del buffer[:next_pos] # type: ignore
                    
                    # Extraer JPEG
                    jpeg_start: int = part.find(b'\xff\xd8')
                    if jpeg_start != -1:
                        with _frame_lock:
                            _current_frame = part[jpeg_start:] # type: ignore
        except Exception as e:
            print(f"⚠️ [Capture] Error de flujo: {e}", flush=True)
        finally:
            for proc in (ffmpeg_p, adb_p):
                if proc:
                    try:
                        proc.terminate()
                    except Exception:
                        pass
            for proc in (ffmpeg_p, adb_p):
                if proc:
                    try:
                        proc.wait(timeout=3)
                    except Exception:
                        try:
                            proc.kill()
                        except Exception:
                            pass
        
        ran: float = time.time() - started
        if ran < 8:
            # Flujo demasiado corto: NO insistir en loop (el churn de
            # exec-out/screenrecord en el dispositivo puede tumbar adbd).
            # Backoff progresivo y reconexión ADB solo en este caso.
            quick_fails += 1
            print(f"⚠️ [Capture] Flujo corto ({ran:.1f}s), intento {quick_fails}. Reconectando ADB...", flush=True)
            try:
                subprocess.run(["adb", "connect", target_adb], capture_output=True, timeout=5)
            except Exception:
                pass
            time.sleep(min(2 * quick_fails, 10))
        else:
            quick_fails = 0
            time.sleep(2)

class StreamingHandler(http.server.BaseHTTPRequestHandler):
    """Manejador HTTP para entrega MJPEG"""
    def log_message(self, format: str, *args: Any) -> None:
        """Silenciar logs HTTP estándar"""
        pass

    def do_GET(self) -> None:
        """Ruta de video stream"""
        global _last_request_time
        _last_request_time = time.time()

        if self.path.startswith('/stream.mjpg'):
            try:
                self.send_response(200)
                self.send_header('Content-Type', 'multipart/x-mixed-replace; boundary=frame')
                self.send_header('Cache-Control', 'no-cache, no-store, must-revalidate')
                self.send_header('Connection', 'close')
                self.end_headers()
                
                while True:
                    with _frame_lock:
                        frame: Optional[bytes] = _current_frame
                    
                    if frame:
                        self.wfile.write(b"--frame\r\n")
                        self.wfile.write(b"Content-Type: image/jpeg\r\n")
                        self.wfile.write(f"Content-Length: {len(frame)}\r\n\r\n".encode())
                        self.wfile.write(frame)
                        self.wfile.write(b"\r\n")
                        self.wfile.flush()
                    
                    time.sleep(0.06) # ~16 FPS
            except Exception:
                print("🔌 [Streamer] Cliente desconectado", flush=True)
                
        elif self.path.startswith('/view'):
            self.send_response(200)
            self.send_header('Content-Type', 'text/html')
            self.end_headers()
            html: str = f"""
            <html><body style="margin:0;background:#000;display:flex;justify-content:center;height:100vh;">
            <img src="/stream.mjpg?t={time.time()}" style="max-height:100%;object-fit:contain;">
            </body></html>
            """
            self.wfile.write(html.encode())
        else:
            self.send_error(404)

class ThreadedServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    """Servidor TCP multi-hilo"""
    allow_reuse_address = True
    daemon_threads = True

def main() -> None:
    """Arranque del servidor de video"""
    if _runtime is not None:
        try:
            rt = _runtime.detect_runtime(force=True)
            if rt.get("state") != "ready" and not _runtime.allow_waydroid_autostart():
                print(f"⏹ Streamer sin runtime de timbre disponible: {rt.get('detail', '')}", flush=True)
                return
        except Exception:
            pass
    # Instancia única por flock (sin matar procesos ajenos con fuser,
    # que dejaba procesos exec-out/screenrecord huerfanos en el dispositivo).
    try:
        import fcntl
        lock_fh = open("/tmp/fina_streamer.lock", "w")
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("⚠️ Ya hay un streamer corriendo. Saliendo.", flush=True)
        sys.exit(0)
    except Exception:
        lock_fh = None  # type: ignore
    
    # Hilos de soporte
    try:
        threading.Thread(target=capture_worker, daemon=True).start()
        threading.Thread(target=watchdog_routine, daemon=True).start()
        
        print(f"📡 Video Streamer Ergen activo en puerto {HTTP_PORT}", flush=True)
        with ThreadedServer(('', HTTP_PORT), StreamingHandler) as server:
            server.serve_forever()
    except KeyboardInterrupt:
        print("\n⏹ Deteniendo servidor.", flush=True)
    except Exception as e:
        print(f"💥 Error fatal en Streamer: {e}", flush=True)
        sys.exit(1)
    finally:
        # Al salir, liberar la captura del dispositivo (no dejar screenrecord).
        reap_device_screenrecord(get_waydroid_ip())

if __name__ == "__main__":
    main()
