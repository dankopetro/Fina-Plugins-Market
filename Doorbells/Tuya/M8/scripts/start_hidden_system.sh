#!/bin/bash
# Inicia el sistema Fina con Weston en modo headless (sin ventana).
# El display virtual sigue produciendo frames para `screenrecord`, así que el
# stream MJPEG del panel de Fina no se congela aunque no haya ventana visible.
echo "🚀 Iniciando Sistema Fina (Modo Invisible / Headless)..."

waydroid_running() {
    timeout 8 waydroid status 2>/dev/null | grep -qiE "Session:[[:space:]]*RUNNING"
}

# 0. Si Waydroid ya está sano NO se toca nada: `session stop` + pkill mataban
#    sesiones en pleno uso (bug real 2026-12-13: la sesión desapareció a las
#    11:06 mientras había una llamada abierta).
if waydroid_running; then
    IP_ACTUAL=$(timeout 5 waydroid status 2>/dev/null | sed -n 's/.*IP address:[[:space:]]*\([0-9.]*\).*/\1/p' | head -n 1)
    IP_ACTUAL="${IP_ACTUAL:-192.168.240.112}"
    echo "✅ Waydroid ya está RUNNING (${IP_ACTUAL}). No se reinicia nada."
    adb connect "${IP_ACTUAL}:5555" >/dev/null 2>&1 || true
    adb -s "${IP_ACTUAL}:5555" shell svc power stayon true 2>/dev/null
    echo "✅ INFRAESTRUCTURA GRÁFICA LISTA."
    echo "Waydroid: ${IP_ACTUAL}:5555"
    exit 0
fi

# 1. Limpieza (Pero NO matamos al monitor)
echo "🧹 Limpiando sesiones previas..."
waydroid session stop 2>/dev/null
pkill -9 -f '[w]aydroid' 2>/dev/null
# Solo se descarta un Weston sin socket vivo: si hay uno sano se reutiliza.
RUNTIME_DIR_PRE="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
if [ ! -S "$RUNTIME_DIR_PRE/wayland-1" ]; then
    pkill -9 -f '[w]eston --' 2>/dev/null
fi
pkill -9 -f '[s]crcpy' 2>/dev/null
# Limpiar sockets
rm -rf /run/user/$(id -u)/waydroid* 2>/dev/null
rm -rf /tmp/waydroid.lock 2>/dev/null

echo "⏳ Esperando 5s..."
sleep 5

# 2. Iniciar Weston en modo headless
echo "🖥️  Lanzando Weston (headless)..."
unset WAYLAND_DISPLAY
unset DISPLAY

# Buscar weston.ini robustamente
SCRIPT_DIR="$( cd "$( dirname "${BASH_SOURCE[0]}" )" && pwd )"
WESTON_CONFIG="./weston.ini"
if [ ! -f "$WESTON_CONFIG" ]; then
    WESTON_CONFIG="$SCRIPT_DIR/../weston.ini"
fi
if [ ! -f "$WESTON_CONFIG" ]; then
    WESTON_CONFIG="$SCRIPT_DIR/weston.ini"
fi
# Ruta absoluta: Weston resuelve rutas relativas dentro de ~/.config y puede
# terminar leyendo otro weston.ini distinto.
WESTON_CONFIG="$(cd "$(dirname "$WESTON_CONFIG")" && pwd)/$(basename "$WESTON_CONFIG")"

RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
WESTON_SOCKET="$RUNTIME_DIR/wayland-1"

echo "📝 Usando config: $WESTON_CONFIG"
# El socket debe estar limpio: si Weston murió con kill -9, el archivo queda
# y el nuevo Weston no puede crearlo (falla el backend headless).
rm -f "$WESTON_SOCKET" "$WESTON_SOCKET.lock" 2>/dev/null
weston --backend=headless --socket=wayland-1 \
       --config="$WESTON_CONFIG" --width=450 --height=820 \
       >> /tmp/fina_weston.log 2>&1 &
WESTON_PID=$!

echo "⏳ Esperando socket Wayland ($WESTON_SOCKET)..."
if timeout 15s bash -c "until [ -S '$WESTON_SOCKET' ]; do sleep 0.5; done"; then
    echo "✅ Weston headless listo (PID $WESTON_PID)."
else
    echo "⚠️ Headless no creó el socket. Reintentando con backend X11..."
    kill "$WESTON_PID" 2>/dev/null
    pkill -9 -f '[w]eston.*backend=headless' 2>/dev/null
    sleep 1
    # X11 necesita DISPLAY y NO debe ver WAYLAND_DISPLAY (Weston elegiría el
    # backend wayland y volvería a fallar).
    unset WAYLAND_DISPLAY
    export DISPLAY="${DISPLAY:-:0}"
    rm -f "$WESTON_SOCKET" "$WESTON_SOCKET.lock" 2>/dev/null
    weston --socket=wayland-1 --config="$WESTON_CONFIG" --width=450 --height=820 &
    WESTON_PID=$!
    if ! timeout 15s bash -c "until [ -S '$WESTON_SOCKET' ]; do sleep 0.5; done"; then
        echo "❌ No se pudo iniciar Weston. Abortando."
        exit 1
    fi
    # Ocultar al tray solo si las herramientas están disponibles.
    if command -v xdotool >/dev/null && command -v kdocker >/dev/null; then
        WID=$(xdotool search --class "weston" | head -n 1)
        if [ -n "$WID" ]; then
            echo "🪄 Dockerizando Weston ID: $WID"
            kdocker -w "$WID" -q -i /usr/share/icons/breeze-dark/status/32/rotation-locked-portrait.svg &
        fi
    fi
fi

# 3. Iniciar WayDroid y comprobar que arrancó de verdad
export WAYLAND_DISPLAY=wayland-1

WAYDROID_IP=$(timeout 5 waydroid status 2>/dev/null | sed -n 's/.*IP address:[[:space:]]*\([0-9.]*\).*/\1/p' | head -n 1)
WAYDROID_IP="${WAYDROID_IP:-192.168.240.112}"

start_waydroid_ui() {
    echo "🧠 Iniciando Interfaz Gráfica WayDroid (Background)..."
    local detected
    detected=$(timeout 5 waydroid status 2>/dev/null | sed -n 's/.*IP address:[[:space:]]*\([0-9.]*\).*/\1/p' | head -n 1)
    if [ -n "$detected" ]; then
        WAYDROID_IP="$detected"
    fi
    if ! pgrep -f "[w]aydroid show-full-ui" >/dev/null 2>&1; then
        waydroid show-full-ui >>/tmp/fina_waydroid_ui.log 2>&1 &
    fi
    echo "⏳ Esperando arranque real de Android (hasta 120s)..."
    local waited=0
    while [ "$waited" -lt 120 ]; do
        detected=$(timeout 5 waydroid status 2>/dev/null | sed -n 's/.*IP address:[[:space:]]*\([0-9.]*\).*/\1/p' | head -n 1)
        if [ -n "$detected" ]; then
            WAYDROID_IP="$detected"
            timeout 5 adb connect "${WAYDROID_IP}:5555" >>/tmp/fina_adb_connect.log 2>&1 || true
            local booted
            booted=$(timeout 5 adb -s "${WAYDROID_IP}:5555" shell getprop sys.boot_completed 2>/dev/null | tr -d '\r')
            if [ "$booted" = "1" ]; then
                echo "✅ Android arrancado en ${waited}s (${WAYDROID_IP}:5555)."
                return 0
            fi
        fi
        sleep 3
        waited=$((waited + 3))
    done
    return 1
}

if ! start_waydroid_ui; then
    echo "⚠️ Waydroid no completó el arranque con Weston headless."
    echo "🔁 Reintentando con backend X11 (oculto al tray si es posible)..."
    waydroid session stop 2>/dev/null
    pkill -9 -f '[w]aydroid' 2>/dev/null
    # No se mata Weston a lo bruto: se reutiliza el que acabamos de lanzar
    # (matar un Weston sano rompía la sesión en pleno uso).
    rm -rf /run/user/$(id -u)/waydroid* 2>/dev/null
    sleep 3
    # X11 necesita DISPLAY y NO debe ver WAYLAND_DISPLAY (elegiria el backend
    # wayland y fallaria contra un compositor inexistente).
    unset WAYLAND_DISPLAY
    export DISPLAY="${DISPLAY:-:0}"
    rm -f "$WESTON_SOCKET" "$WESTON_SOCKET.lock" 2>/dev/null
    weston --socket=wayland-1 --config="$WESTON_CONFIG" --width=450 --height=820 >>/tmp/fina_weston.log 2>&1 &
    WESTON_PID=$!
    if ! timeout 15s bash -c "until [ -S '$WESTON_SOCKET' ]; do sleep 0.5; done"; then
        echo "❌ Weston X11 tampoco creó el socket. Abortando."
        exit 1
    fi
    # Restaurar: Waydroid debe conectarse al socket wayland-1 de ESTE Weston.
    export WAYLAND_DISPLAY=wayland-1
    if command -v xdotool >/dev/null && command -v kdocker >/dev/null; then
        WID=$(xdotool search --class "weston" | head -n 1)
        if [ -n "$WID" ]; then
            echo "🪄 Dockerizando Weston ID: $WID"
            kdocker -w "$WID" -q -i /usr/share/icons/breeze-dark/status/32/rotation-locked-portrait.svg &
        fi
    fi
    if ! start_waydroid_ui; then
        echo "❌ Waydroid no respondió tampoco con X11. Abortando."
        exit 1
    fi
fi

# 4. Evitar que Android apague el display (mantiene el stream vivo)
adb -s "${WAYDROID_IP}:5555" shell svc power stayon true 2>/dev/null
adb -s "${WAYDROID_IP}:5555" shell settings put system screen_off_timeout 2147483647 2>/dev/null

echo "✅ INFRAESTRUCTURA GRÁFICA LISTA."
echo "Weston PID: $WESTON_PID"
echo "Waydroid: $WAYDROID_IP:5555"
