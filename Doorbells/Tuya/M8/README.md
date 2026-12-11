# 🔔 Plugin Tuya Doorbell Sniper (Timbre Inteligente M8)

Este plugin dota a tu asistente Fina Ergen de la capacidad de responder a videoporteros y timbres fabricados bajo la plataforma **Tuya Smart / Smart Life** (como el Timbre de videovigilancia Tuya M8).

## 🚀 Funcionalidades Incluidas
*   **Alerta en Tiempo Real**: Si tocan el timbre físico, Fina interrumpirá su proceso para avisarte: `"Están tocando el timbre de la puerta"`.
*   **Visualización Rápida (Stream)**: Fina levantará una interfaz visual en tu escritorio para que puedas ver la cámara del timbre y saber quién está afuera *"sin salirte de tus quehaceres"*.
*   **Finalizar Visitas**: Una vez que verificas la cámara, usa el comando `"Cuelga el timbre"` para cerrar la ventana del stream de video del tuya doorbell.

## 🆕 v3.5.10 — Detección confiable e IP opcional
*   **Sin falsos avisos al arrancar:** establece una línea base de notificaciones, ignora las persistentes/de servicio y solo avisa ante un toque nuevo y fresco.
*   **Persistencia:** recuerda los avisos ya vistos en `~/.config/Fina/doorbell_notif_state.json` (reiniciar Fina no repite el aviso).
*   **No hace falta configurar la IP:** el toque se detecta por las notificaciones de la app Tuya en Waydroid. La **MAC** es la identidad estable y la IP se resuelve sola cuando el equipo está despierto.
*   **Asignación desde la UI:** en *Escanear Red* elegí el tipo **Timbre** para guardar su MAC automáticamente.

## 🧪 Pruebas sin tocar el timbre
*   **Flujo completo (simulado):** `python3 test_doorbell.py` abre el panel/stream, interactúa con Waydroid y cuelga la visita. No requiere que toques el timbre.
*   **Solo la lógica de detección (offline):** `python3 test_doorbell_parser.py` simula volcados de `dumpsys notification` y verifica línea base, toque nuevo, notificación vieja, de servicio y de estado. No necesita ADB/Waydroid.
*   **Solo cámara/stream:** desde la UI, la tarjeta **“Timbre Cam”** ejecuta el monitor con `--trigger` (muestra el stream ~3 s).


## 🛠️ Cómo Instalar este Plugin (Modo Manual)

Evita las frustraciones y utiliza el **instalador de Fina Market** interactivo desde dentro de tu aplicación Fina Ergen para incorporar este dispositivo.

Si debes instalar el plugin manualmente:
1.  Descarga el plugin entero de este repositorio.
2.  Extrae la carpeta del dispositivo `Doorbells/Tuya/M8/`.
3.  Pégalo dentro de `[Ruta-Fina-Ergen]/plugins/Doorbells/Tuya/M8/`.

## ⚙️ Requisitos y Android
Para extraer el Stream, este plugin utiliza un emulador o un Smartphone físico ("Mobile Hub") conectado a la misma computadora. 

El Móvil de puente necesita:
*   Tener la aplicación `Smart Life` o `Tuya Smart` instalada.
*   Mantener el teléfono (o máquina virtual/`Waydroid`) conectado a Fina por `ADB`.
*   Tener iniciada la sesión donde está emparejado tu Timbre M8.
