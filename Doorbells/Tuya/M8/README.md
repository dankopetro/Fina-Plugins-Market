# 🔔 Plugin Tuya Doorbell Sniper (Timbre Inteligente M8)

Este plugin dota a tu asistente Fina (Seinen y Ergen) de la capacidad de responder a videoporteros y timbres fabricados bajo la plataforma **Tuya Smart / Smart Life** (como el Timbre de videovigilancia Tuya M8).

## 🆕 v3.6.1 — Voz audible del timbre en Fina Seinen

- **Bug corregido (prueba física en Seinen):** el monitor sintetizaba el saludo pero no encontraba piper ni el modelo en la instalación de Seinen (`/usr/lib/Fina Seinen/binaries/piper-x86_64-unknown-linux-gnu` y `~/.config/Fina/voice_models` con `XDG_CONFIG_HOME`), así que el timbre quedaba mudo.
- `_find_piper()` ahora busca también las rutas de Seinen (`.deb`/`AppImage`, `src-tauri/binaries`), las de Ergen Lite (`/usr/lib/Fina-Ergen Lite/binaries`) y el módulo `piper`/`piper1-gpl`; `_find_voice_model()` respeta `get_config_dir()`/`XDG_CONFIG_HOME` y `VOICE_MODELS_PATH`, y prefiere `es_MX-ald-medium`, `es_AR-daniela-high`, etc.
- `synthesize_doorbell_voice()` usa la CLI correcta según runtime (`python -m piper --length-scale --output-file` para el módulo; `--length_scale --espeak-data --output_file` para el binario) y localiza `libpiper_phonemize`/`espeak-ng-data` tanto en Seinen como en Ergen. Con el binario bundleado prioriza modelos compatibles (`es_MX-claude-high`, `es_MX-laura-high`, `es_AR-daniela-high`) y relega `es_MX-ald-medium` (que crashea ese Piper) al final; con el módulo `piper1-gpl` conserva el orden y comportamiento de Ergen.

## 🆕 v3.6.0 — Runtime propio del plugin (ADB físico / Waydroid) y compatibilidad Seinen

- El plugin detecta su runtime en orden: **Android físico por ADB con la app Tuya** → **Waydroid activo con la app** → **Waydroid instalado sin sesión/app** → nada.
- Incluye su propio `scripts/start_hidden_system.sh` + `weston.ini`, `waydroid_runtime.py` y `setup_runtime.py`:
  - `setup_runtime.py --status` devuelve JSON con el estado del runtime (sin tocar nada). Lo consulta el panel de Timbres de Seinen.
  - `setup_runtime.py --setup` es idempotente y solo actúa con consentimiento explícito: inicia Waydroid si ya está instalado y detenido; nunca instala paquetes con `sudo` ni descarga apps. Si falta Waydroid o la app Tuya, explica qué hacer y devuelve código de error.
- **Cero efectos secundarios al importar o iniciar**: en Fina Seinen (`FINA_FLAVOR=seinen`) el monitor/streamer salen limpios si no hay runtime o si Waydroid está detenido; no instalan, inician ni reinician Waydroid. En Fina Ergen se conserva el auto-arranque histórico y todos los scripts/argumentos existentes (`monitor_ergen.py`, `hangup_doorbell.py`, `doorbell_status.py`, `streamer.py`, `--trigger`, `--hangup`, `--liveview`, etc.).
- `plugin.yaml` agrega claves `runtime`, `setup_script`, `discovery` (OUIs Tuya `34:5B:BB`, `18:69:D8`, `10:D5:61`) y el bloque `doorbell` con hooks (`status_script`, `hangup_script`) que los loaders de Ergen ignoran sin problema. El core liviano de Seinen usa `discovery` para sugerir este plugin en el panel de Timbres.

## 🚀 Funcionalidades Incluidas
*   **Alerta en Tiempo Real**: Si tocan el timbre físico, Fina interrumpirá su proceso para avisarte: `"Alguien está en la puerta"`.
*   **Atención automática por nombre de nodo**: Fina toca el nodo **“Atender”** de la notificación de Tuya (no coordenadas fijas), espera la conexión y hace **push-to-talk** sobre el nodo del micrófono para avisar que será atendido.
*   **Visualización Rápida (Stream)**: el panel de Fina muestra la cámara del timbre (`:8555`) mientras Weston corre en modo **headless** (sin ventana), de modo que el video nunca se congela.
*   **Finalizar Visitas**: Fina corta tocando el nodo **“Colgar”**. También podés decir `"Cuelga el timbre"`.

## 🆕 v3.5.38 — La pregunta de cierre sale a los ~2 s del colgado (aviso apenas sale el tap)

- **Bug corregido (visto en vivo 2026-12-16 20:47):** entre el tap de colgar y la pregunta «¿Cierro la ventana del timbre?» pasaban **6,5 s** (chequeo ANR post-tap + sleep + cleanup en serie antes de notificar). Ahora `hang_up_doorbell(notify_early=True)` emite `doorbell-hangup` **apenas sale el tap** en todos sus caminos (nodo rápido, nodo encontrado, notificación, respaldo), antes del chequeo ANR; flag `_HANGUP_NOTIFIED` evita el doble aviso al final del flujo. La pregunta por voz sale a los ~2 s (tap + síntesis).
- El `--hangup` manual conserva el comportamiento anterior (sin aviso temprano).

## 🆕 v3.5.37 — Contador regresivo del cupo diario de vistas en vivo, con límite aprendido del -23

- **El número diario de Tuya no es público** (verificado: no está en la consola de desarrollador — es cuota de la app de consumo). Entonces el monitor lo **aprende**: persiste `~/.config/Fina/doorbell_preview_state.json` (fecha, intentos, límite aprendido). Sin dato, presupuesto asumido 10/día (display ~N, sin bloqueo duro); al recibir el **-23**, guarda `limite_aprendido = intentos de hoy` y de ahí en más **ni intenta** (evento `doorbell-preview-quota` → voz localizada + cierre del panel). Al día siguiente el contador resetea y el límite aprendido queda como presupuesto inicial.
- Publica el estado (`doorbell-preview-state`) para el **badge regresivo** del panel: *«Vistas en vivo hoy: N · restantes est.: ~R»*.

## 🆕 v3.5.36 — Si Tuya dice «límite máximo de vista previa (-23)», se corta sin reintentar

- **Nuevo corte por cupo (visto en vivo 20:54):** tras varios intentos de vista en vivo en el día, Tuya respondió *«Se ha alcanzado el límite máximo de vista previa actual (-23)»* con botones Reintentar/Ayuda. Las **llamadas no se ven afectadas** (la de las 20:53 conectó y habló perfecto); el límite es solo para la vista previa de la página del dispositivo.
- Ahora el bucle de confirmación detecta `límite máximo` / `vista previa` / `(-23)` en el dump y **sale ya** con la salida honesta (voz + cierre del panel), **sin re-tocar** el centro de video: re-tocar en ese estado solo abre otra sesión de preview contra el mismo límite.

## 🆕 v3.5.35 — La vista en vivo espera la negociación del canal cifrado (y avisa si el timbre se duerme)

- **Bug corregido (visto en vivo 20:42):** tras colgar, Tuya muestra *«Está construyendo un canal cifrado…»* y el timbre se durmió a mitad de la negociación (*«El dispositivo está en reposo»*) dejando el spinner eterno. El chequeo «sin reposo» además **confirmaba en falso** durante la negociación (sin «en reposo» todavía) y el proceso terminaba sin avisar.
- **Ahora:** los textos de negociación (`canal cifrado`, `configurando`, `recuperando`, `conectando`) cuentan como *en curso*; si persisten >20 s se re-toca el centro de video **una sola vez**; si el dump dice «en reposo» (equipo dormido) o vence el plazo de 60 s, **salida honesta**: mensaje hablado localizado + cierre del panel (`doorbell-close-window`) en vez de pantalla muda.

## 🆕 v3.5.34 — La conexión tiene 50 s para concretarse (y el panel avisa si no llega)

- **`wait_for_connection` 25→50 s:** el 2026-12-14 12:22 la negociación seguía en «Llamando en progreso…» a los 25 s y el monitor colgaba — el usuario veía el panel sin video y creyó que el stream estaba roto (el streamer andaba: la pantalla de llamada era la que no tenía canal de media). Ahora Tuya tiene 50 s, igual que `--liveview`.
- **Evento `doorbell-connection-failed`** al vencer el plazo (antes de colgar): la UI muestra el motivo honesto (*«La llamada no llegó a conectarse con el timbre. Sin video en vivo.»*) en vez de una pantalla muda.
- **`tap_node` con timeout 10 s + 1 reintento:** el tap de colgar de las 12:22:38 travó los 6 s anteriores (ADB lento con la app decodificando).

## 🆕 v3.5.33 — `--liveview` ya no corta la sesión que está conectando (y stream sin reopens cada 3 min)

- **Bug corregido (visto en vivo 11:42):** si Tuya tardaba en conectar («configurando transmisión»), el plazo de 25 s vencía y el propio proceso salía con BACK, **cortando la vista que el usuario estaba mirando**. Ahora el plazo es 60 s con chequeos por dump sin «en reposo» cada ~8 s y **nunca sale con BACK ante la duda**: la página del dispositivo queda como está y cierra el usuario con el comando/botón de cierre.
- `screenrecord` se mantiene en `--time-limit 180`: probado en el dispositivo, Android/Waydroid rechaza límites mayores («outside acceptable range [1,180]») y el flujo quedaba muerto. El reinicio suave cada 180 s sigue siendo el comportamiento correcto.

## 🆕 v3.5.32 — Detección por actividad robusta: foco real entre todos los displays

- `focused_activity()` ahora parsea **todos** los `mCurrentFocus` del volcado y prefiere el de Tuya. Antes tomaba solo el primero, que a veces es `FallbackHome`: el monitor quedó ciego a una llamada real en pantalla (2026-12-14 11:12, timbre tocado sin detectar pese a actividad al frente y video en vivo).

## 🆕 v3.5.31 — Stream a resolución nativa (450×820 NI 1,5 Mbps, 15 fps q14)

- El streamer capturaba a 320×576@500 kbps (optimización de latencia de febrero) y el panel lo estiraba a 450×720: borroso por upscale + macro-bloques. Ahora captura a la resolución nativa del display Waydroid y ffmpeg entrega MJPEG a 15 fps calidad 14. Vigilar CPU durante llamadas: si reaparece inestabilidad, el punto medio es 400×720@1 Mbps.

## 🆕 v3.5.30 — Salir de la vista en vivo vuelve al home (y el botón Colgar también)

- Nuevo modo `--liveview-close`: si la actividad enfocada es la página del dispositivo (`TRCTSmartCameraPanelActivity`), sale con BACK y verifica que volvió al home. Lo invocan el intent de voz «cerrá la cámara del timbre» (core 3.6.21) y el propio `hang_up_doorbell()` cuando se cuelga desde la vista en vivo en vez de desde la llamada.
- Antes, cerrar el panel de Fina dejaba la sesión de video abierta en Waydroid hasta que Tuya la cortaba sola.

## 🆕 v3.5.29 — La batería del timbre vuelve a leerse (credenciales en settings)

- `doorbell_status.py` ahora cae a `apis.TUYA_ACCESS_ID/SECRET/REGION/DEVICE_ID` en `settings.json` cuando falta `tuya_config.json` (el archivo se había perdido y el widget quedaba en el 90 % de ejemplo para siempre). La suscripción IoT Core del proyecto quedó reactivada, así que la consulta de estado por nube vuelve a responder el DP `wireless_electricity` con el último valor reportado por el equipo.

## 🆕 v3.5.28 — Modo `--liveview`: mostrar la cámara del timbre por voz dentro de la ventana post-toque

- Nuevo modo `--liveview [mensaje_fallo]` pensado para el comando de voz *"mostrame el timbre"*: navega por nodos (`tv_enter_panel` «Ver el Dispositivo» → zona de video) y confirma con movimiento por captura + dump sin «en reposo». Solo funciona dentro de la ventana despierta posterior a un toque (probado: dormido no despierta por ningún canal).
- Si no despierta, habla el mensaje de fallo recibido (ya localizado por el handler de Fina) y vuelve al home.

## 🆕 v3.5.27 — Esperas por captura de pantalla, confirmaciones por UI Automator (cero dumps durante la negociación)

La traba de Tuya tras atender volvió con síntesis serial y cadencia 5 s (14:14). Revisando el historial: conectó siempre con ≤5 dumps durante la negociación y se trabó siempre con ≥7, en todas las versiones. Además, la edición 3.5.25 había dejado por error DOS volcados por intervalo en `wait_for_connection` (corregido acá de paso).

- **Espera del botón verde y de la conexión por captura** (`screencap` vía SurfaceFlinger, sin recorrer el hilo de UI de la app): el verde del botón y la barra inferior de PTT se detectan por píxeles.
- **UI Automator confirma los dos momentos:** un dump confirma `enabled=true` antes de tocar Atender, y otro confirma timer/PTT antes de presionar. La captura solo sugiere; el dump manda. Dumps durante la negociación: ~2.
- Fallback a dumps si la captura no confirma (timeout de fase), con el mismo diagnóstico `connection_failed`.

## 🆕 v3.5.26 — Síntesis serial tras conectar y poll de `enabled` a 1,2 s (la traba era esto, no la cadencia)

- Dos llamadas seguidas se trabó la app tras atender (13:50 con dumps a 2,5 s **y** 13:56 ya de vuelta a 5 s): la cadencia quedó exonerada. El factor común nuevo era la **síntesis en hilo durante la negociación** (piper a plena CPU mientras Tuya abre el canal) y el poll de `enabled` a 0,8 s.
- La síntesis vuelve a ser **serial tras detectar la conexión** (patrón de las llamadas exitosas 12:46/13:05/13:26; suma ~1,4 s) y el poll de `enabled` regresa a **1,2 s**.
- Se mantienen: dumps de conexión cada 5 s, detección de trabamiento, recuperación post-colgar robusta y diagnóstico `connection_failed`.

## 🆕 v3.5.25 — Dumps de conexión de vuelta a 5 s (la app se trababa a 2,5 s) y recuperación robusta

- **Causa de la traba (13:50):** atendió, nunca llegó a conectada en pantalla en 25 s y el tap de colgar dio timeout (hilo principal bloqueado). Las 3 llamadas exitosas previas usaron dumps cada 5 s; esta primera con 2,5 s se trabó durante la negociación.
- Vuelve la cadencia de **5 s / máx. 5 dumps** para detectar la conexión.
- **Detección de trabamiento:** dos volcados vacíos seguidos durante la negociación → se intenta recuperar del ANR y se aborta rápido en vez de quemar 25 s.
- **Post-colgar:** si el chequeo tras el tap no obtiene dump (probable wedge), la recuperación ANR se intenta igual.
- **Diagnóstico automático** (`connection_failed`: XML + contexto) cuando la conexión no llega.

## 🆕 v3.5.24 — Ritmo de llamada recortado: la pregunta llega a los ~14 s del tap

- **Escucha tras el saludo 6→3 s**, asentamiento del micrófono 0,9→0,7 s, chequeo ANR post-colgar con timeout de dump de 2 s y `wait_for_call_end` acotado a 2,5 s. La frase completa (4,3 s) sigue siendo el piso; el resto del overhead quedó en ~2 s.

## 🆕 v3.5.23 — Micrófono asentado y fuente restituida antes de hablar (sin auto-escucha)

- **Arranque de frase completo:** tras el DOWN se espera 0,9 s a que Tuya abra su micrófono antes de reproducir (con la latencia recortada, DOWN y play eran casi simultáneos y el visitante perdía el comienzo).
- **Sin auto-escucha de Fina:** la fuente de captura por defecto se restituye *antes* de reproducir el saludo (el stream de Tuya ya nació enlazado al sink virtual; el bucle de escucha de Fina vuelve a su micrófono real). Antes, durante la reproducción Fina se escuchaba a sí misma vía `FinaVoice.monitor` y respondía "Intente de nuevo".

## 🆕 v3.5.22 — Latencia total del ciclo bajo control: voz a los ~3 s, pregunta a los ~20 s

Medido en vivo (2026-12-13, 13:05): detección→atender 5,0 s, tap→voz 10,2 s, tap→pregunta de cierre 76 s. Recortes aplicados (sin tocar la semántica por nodos):

- **Síntesis en paralelo:** el saludo se sintetiza en un hilo apenas se toca "Atender", solapado con la negociación de Tuya (~3 s, el piso real); al conectar, el WAV ya está.
- **Ruteo directo:** la fuente de captura pasa a `FinaVoice.monitor` primero (una llamada `pactl`); en dos llamadas reales el stream de Waydroid nunca apareció con ese nombre antes del PTT y quemaba ~3 s de reintentos.
- **PTT y colgar desde el último dump:** si el volcado de conexión es reciente (<2,5 s para el PTT), se presiona desde ahí sin pedir otro dump; el colgar reutiliza el último nodo conocido con el chequeo ANR post-tap de un solo intento.
- **Detección más rápida:** dumps de conexión cada 2,5 s (antes 5 s), el dump inicial de atender se reutiliza como chequeo ANR + primer poll de `enabled`, intervalo de poll 0,8 s y ping diagnóstico cada 3 loops.
- **Cierre acotado:** escucha tras el saludo 10→6 s, limpieza de Tuya sin sleeps si ya está al frente, `wait_for_call_end` con tope de 4 s.

## 🆕 v3.5.21 — La voz de Fina llega al visitante: síntesis piper directa + paplay bloqueante al sink virtual

Medido en vivo (2026-12-13, 12:11, ciclo completo OK pero sin voz en el timbre): el PTT se soltaba ~1,4 s después de pedir la voz y `utils.py` recién terminaba de importar 4,5 s más tarde; además `utils.speak` reproduce con `aplay`, que ignora el sink virtual.

- **Síntesis antes de presionar:** `synthesize_doorbell_voice()` invoca Piper directo (con `LD_LIBRARY_PATH` y `espeak-ng-data` bundleados, igual que `utils.py`; 1,5 s medidos) apenas conecta la llamada.
- **Reproducción bloqueante al destino correcto:** `paplay --device=FinaVoice <wav>` con espera real, **con el PTT presionado**; recién ahí se suelta. Fallback degradado a `utils.speak` con espera larga si la síntesis falla.
- **`route_virtual_mic` con reintentos y log:** busca el stream de Waydroid durante ~3 s y lo mueve a `FinaVoice.monitor`; si no aparece, cambia la fuente por defecto y la restaura al soltar el PTT.

## 🆕 v3.5.20 — El panel de la UI se cierra también cuando no se puede atender

- Los caminos "no se pudo atender" (botón que nunca se habilita / recuperación de ANR) y "excepción en el flujo" ahora emiten `doorbell-hangup`: sin ese evento el overlay de la UI quedaba abierto en "Iniciando Enlace..." para siempre (real 2026-12-13, 11:55).

## 🆕 v3.5.19 — ANR verificado, sin re-atender llamadas muertas y menos dumps al atender

Toque real 2026-12-13 11:54: se detectó por pantalla de llamada y se atendió por nodo al habilitarse (del lado del timbre la cámara se abrió), pero la app se colgó al mostrar el video (ANR) y nunca llegó a conectada en pantalla.

- **Recuperación ANR verificada con reintentos:** tras "Esperar" se espera 5 s y se re-vuelca; "Cerrar app" se reintenta hasta 3 veces verificando que el diálogo desaparezca (un toque en plena transición caía sobre la ventana de abajo y el proceso sobrevivía).
- **ANR después del tap de colgar:** el diálogo puede aparecer recién ~5 s después del tap bloqueado; `hang_up_doorbell()` ahora chequea ANR tras tocar (nodo, notificación y respaldo) y `wait_for_call_end()` también recupera si la pantalla no cierra.
- **Sin re-atender la misma llamada:** la detección por actividad dispara sólo en el flanco de subida (la pantalla estaba abierta → no vuelve a disparar tras el cooldown, como pasó a las 11:55:47).
- **Menos volcados durante la negociación:** esperar `enabled=true` cada 1,2 s (antes 0,6 s) y conectar con dumps cada ~5 s (máx. 5) en 25 s (antes 15 s): cada dump carga el hilo de UI mientras Tuya abre el video.

## 🆕 v3.5.18 — Ping de diagnóstico tolerante a la radio dormida del timbre

- `is_device_online()` pasa de 1 paquete/1 s a **2 paquetes/2 s**: el M8 duerme la radio Wi-Fi entre ráfagas y el ping de un paquete lo daba por desconectado en falso (manual: 3/3 OK), con spam de "se ha desconectado" y escaneos de MAC innecesarios. El ping es sólo diagnóstico: la detección del toque sigue siendo por notificación + pantalla de llamada.

## 🆕 v3.5.17 — Recuperación ante ANR de Tuya y dumps de UI más livianos

Validado con toque real (2026-12-13, 11:41): el timbre se detectó por pantalla de llamada y se atendió por nodo al habilitarse, pero al negociar el video Tuya se colgó (diálogo ANR "Tuya no responde") y bloqueó todos los toques.

- **Recuperación de ANR por nombre de nodo:** `recover_from_anr()` busca `android:id/aerr_wait` ("Esperar") y, si la app no responde, `android:id/aerr_close` ("Cerrar app"), relanza Tuya al frente y deja la llamada cerrada. Se invoca antes de atender, al esperar conexión y antes de colgar.
- **Menos volcados de UI durante el video:** `wait_for_connection()` sondea primero el foco (barato) y vuelca la jerarquía como máximo cada ~3 s y 6 veces; el diagnóstico reutiliza el último XML válido (`LAST_UI_XML`) en vez de pedir un dump extra.
- **Tap con más margen:** `input tap` pasa de 4 s a 6 s de timeout (con la app decodificando video, ADB tardaba en devolver el OK).
- **Prueba virtual ampliada:** el simulador incluye el diálogo ANR y verifica que atender/colgar recuperan la app tocando "Esperar"/"Cerrar app" por nodo, sin tocar a ciegas.

## 🆕 v3.5.16 — Un solo monitor y panel de video en el toque real

- **Instancia única con `flock`:** `plugin_manager` lanza el monitor al iniciar Fina y también puede haber uno lanzado a mano; dos monitores duplicaban la respuesta y se peleaban por los toques. El segundo ahora sale solo (`/tmp/fina_doorbell_monitor.lock`). `--hangup`, `--trigger` y `--ui-probe` no toman el lock.
- **Streamer sin huérfanos:** corta `screenrecord` del dispositivo antes de cada flujo y al salir, y detecta su propio proceso leyendo `/proc` (el `pgrep -f` coincidía con shells que mencionaban el archivo).
- **Panel de video:** la UI abre el panel y fija la URL del stream en ambos caminos de `doorbell-ring`; al colgar libera el stream.

## 🆕 v3.5.15 — Atender esperando `enabled=true`, detección por pantalla de llamada y PTT real

Validado **en vivo** contra el timbre físico (2026-12-13, 11:04):

- **El botón de atender aparece deshabilitado.** Al abrirse la llamada Tuya deja `speaker_accept` con `enabled=false` y un spinner mientras negocia el canal (~3 s). Android descarta los toques sobre nodos deshabilitados, así que `answer_doorbell()` ahora usa `wait_for_enabled_node()` y solo toca cuando el nodo está realmente habilitado (reintenta cada 0,6 s hasta 20 s).
- **Detección por actividad, no solo por notificación.** Con Tuya en primer plano el full-screen intent abre `NewDoorBellDirectCameraActivity` en **~90 ms** y muchas veces **no publica notificación**. El bucle ahora también dispara si esa actividad tiene el foco (`call_screen_visible()`), fuera del periodo de gracia.
- **PTT de la UI actual:** el nodo es `fl_single_talk` / `ll_single_talk_button` ("Mantener para hablar"); se presiona con `input motionevent DOWN` → voz de Fina → `UP`. Verificado: al mantener aparece "Soltar para enviar" y el overlay "Intercomunicador en…".
- **Colgar sin riesgo de hablar:** `tv_doorbell_close` se mueve en llamada conectada a `[15,723][69,777]`; el respaldo proporcional pasa a `(0.09, 0.91)` para **no** caer sobre la barra del PTT.
- **Sin re-atender llamadas muertas:** `wait_for_call_end()` confirma que la pantalla de llamada desapareció tras colgar.
- **`ensure_tuya_running()` deja Tuya EN PRIMER PLANO:** en background Android la marca idle, bloquea la vibración, no publica notificación y deja el botón deshabilitado.
- **`ensure_infrastructure()` no reinicia si Weston y ADB están sanos** (el reinicio mataba la sesión en pleno uso); si ADB cae con Weston vivo hace un reinicio suave solo del contenedor.
- **IP/MAC del timbre:** `TIMBRE_IP` corregida y `TIMBRE_MAC` aprendida; `scan_tuya_oui()` permite reencontrarlo por OUI si cambia de IP.
- **Recordatorio de diagnóstico:** `uiautomator dump` falla mientras se mantiene el PTT ("no idle"); el plugin no vuelca la UI durante el hold.

## 🆕 v3.5.14 — Sin force-stop de Tuya y prueba virtual del ciclo

- **Causa raíz de timbres perdidos:** el cleanup hacía `am force-stop com.tuya.smart`; Android deja el paquete en `stopped=true` y **no entrega push**, así que el siguiente toque nunca llegaba a Waydroid (verificado en vivo: `stopped=true`, 0 procesos, 0 notificaciones). Ahora el cleanup solo usa HOME/BACK.
- **`ensure_tuya_running()`:** si Tuya no está corriendo, el monitor la relanza al detectar infraestructura viva y cada ~45 s durante la vigilancia.
- **Sin píxeles fijos:** el respaldo de colgar es proporcional (0.25, 0.90) y el de PTT busca los nodos `fl_accept`/`speaker_accept` de la UI actual antes de cualquier respaldo.
- **Prueba virtual nueva:** `test_ring_flow_sim.py` ejecuta el ciclo completo contra capturas reales de UI Automator con un Android simulado y verifica que atender/PTT/colgar caen en el centro exacto de sus nodos, incluyendo controles ocultos y ausencia de PTT.

## 🆕 v3.5.13 — Colgar y PTT robustos, streamer sin churn

- **Colgar:** reintenta revelando controles y solo busca en la sombra si no está en la pantalla de llamada; respaldo proporcional al botón real.
- **PTT:** si la barra se oculta, la revela, rebusca el nodo y en esta UI de Tuya mantiene presionado `fl_accept`.
- **Streamer:** instancia única con `flock` (se elimina `fuser -k`), backoff ante flujos cortos y sin `disconnect` de ADB (evita carreras con el watchdog).
- **Arranque:** logs persistentes de script/streamer en `~/.config/Fina/Logs/`.

## 🆕 v3.5.12 — Arranque Android confiable y auto-reparación de ADB

- **Espera realista:** el arranque en frío de Waydroid tarda más de 60 s. Ahora `wait_for_adb` espera **180 s** (y la infraestructura hasta **240 s**) mostrando progreso cada 15 s.
- **Reconexión limpia:** antes de declarar "Weston fantasma" se hace `adb disconnect` + `adb connect` y se verifica `sys.boot_completed=1`.
- **Auto-reparación:** el bucle revisa ADB cada ~10 ciclos; si está caído u `offline`, reconecta y, si no vuelve, reconstruye la infraestructura. Ya no queda en vigilancia pasiva sin poder leer notificaciones.
- **Streamer:** ADB por defecto `192.168.240.112:5555` y reconexión antes de cada captura; no se lanzan copias duplicadas.

## 🆕 v3.5.11 — Timbre por nombre de nodo + stream headless
*   **UI Automator:** atender, push-to-talk y colgar se resuelven buscando `resource-id`, texto o `content-desc` (`Atender`/`Answer`, `Colgar`/`Hang up`) y tocando el centro del nodo. Las coordenadas fijas quedan solo como último respaldo.
*   **`postTime=0` corregido:** cuando Tuya no publica la hora de la notificación, se usan otros campos (`when`, `creationTime`, …) y, si tampoco existen, el aviso se dispara por ser una notificación **nueva** respecto de la línea base.
*   **Re-timbre garantizado:** los IDs que dejan de estar activos se podan, así un segundo toque con la misma clave vuelve a avisar.
*   **Weston headless:** `scripts/start_hidden_system.sh` ya no usa `kdocker`/`xdotool`; el display virtual produce frames siempre y se evita que Android duerma con `svc power stayon true`.
*   **Diagnóstico:** `monitor_ergen.py --ui-probe` lista los nodos visibles y guarda el dump en `~/.config/Fina/Logs/<fecha>/doorbell_ui_*`.

## 🧪 Pruebas sin tocar el timbre
*   **Flujo completo (simulado):** `python3 test_doorbell.py` abre el panel/stream, interactúa con Waydroid y cuelga la visita. No requiere que toques el timbre.
*   **Solo la lógica de detección y selectores (offline):** `python3 test_doorbell_parser.py` simula volcados de `dumpsys notification` (incluido `postTime=0`) y XML de UI Automator, y verifica línea base, toque nuevo, notificación vieja, de servicio, re-timbre y selectores por id/texto. No necesita ADB/Waydroid.
*   **Nodos reales de tu pantalla:** `python3 monitor_ergen.py --ui-probe` con la notificación o la app abierta a mano.
*   **Solo cámara/stream:** desde la UI, la tarjeta **“Timbre Cam”** ejecuta el monitor con `--trigger`.

## 🆕 v3.5.10 — Detección confiable e IP opcional
*   **Sin falsos avisos al arrancar:** establece una línea base de notificaciones, ignora las persistentes/de servicio y solo avisa ante un toque nuevo y fresco.
*   **Persistencia:** recuerda los avisos ya vistos en `~/.config/Fina/doorbell_notif_state.json` (reiniciar Fina no repite el aviso).
*   **No hace falta configurar la IP:** el toque se detecta por las notificaciones de la app Tuya en Waydroid. La **MAC** es la identidad estable y la IP se resuelve sola cuando el equipo está despierto.
*   **Asignación desde la UI:** en *Escanear Red* elegí el tipo **Timbre** para guardar su MAC automáticamente.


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
