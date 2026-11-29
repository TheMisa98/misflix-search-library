# Pendientes del proyecto

Solo lo que **hay que hacer**. Corte: **2026-11-22**. Lo que se cierra se borra de aquí en
la misma rama que lo cierra. Lo que se decide al hacerlo va a `docs/DECISIONS.md`, y cómo
queda hecho, a `docs/ARCHITECTURE.md`.

**Estado** dice quién tiene la siguiente acción: *listo para trabajar* o *espera al
usuario*.

| # | Área | Qué hay que hacer | Estado | Fuente |
|---|---|---|---|---|
| `P-1` | Subtítulos | **Verificar mejor contra la voz.** Contra la voz sola, el 14 % de los subtítulos correctos no se distingue del azar (calibración del 2026-11-22). Por eso 30 subtítulos restaurados siguen `dudoso`: de Grimm, The Office, Silicon Valley, The Bear y una película, todos sin subtítulo inglés con qué comparar. Propuesta: detectar el habla con el VAD de Silero que trae libwhisper 1.8.1 (`whisper_vad_*`) en vez de con los niveles de volumen, recalibrar y subir `VERIFIER_VERSION` para que los dudosos se reevalúen solos | listo para trabajar | [La voz sola nunca saca un subtítulo](DECISIONS.md) (2026-11-22) |
| `P-2` | Infraestructura | **Dockerizar.** Propuesta: empezar por el servicio de subtítulos, porque el CLI interactivo necesita la terminal Kitty del host para las portadas. Puntos abiertos en las notas de abajo | listo para trabajar | pedido del usuario (2026-11-22) |
| `P-5` | Interfaz | **Interfaz web: lo que falta.** Vive en su propio repo, `centro-de-mando` (`~/Documentos/proyectos/centro-de-mando`), junto con el monitoreo de servicios y contenedores. Quedan afuera: editar la configuración desde la web y bajar series (hoy, solo por la CLI) | listo para trabajar | pedido del usuario (2026-11-22, 2026-11-29) |

## Notas para arrancar

### P-1 — Verificar mejor contra la voz

- Hoy el habla se detecta por volumen: `detect_speech` (`core/subtitles/speech.py`)
  trabaja sobre los niveles que extrae ffmpeg. La verificación compara los inicios de
  línea del subtítulo con esos tramos (`check_against_speech` en `core/subtitles/sync.py`).
- El VAD de Silero de whisper.cpp necesita su propio modelo en formato ggml, aparte
  del de whisper.
- Hay que recalibrar como el 2026-11-22, con pares subtítulo–video correctos y de otro
  episodio sacados de la biblioteca. La regla tiene que seguir sin aceptar ningún
  subtítulo de otro episodio.
- Al subir `VERIFIER_VERSION`, la pasada siguiente reevalúa los `dudoso` y
  `no_encontrado`. Los intentos fallidos se vuelven a verificar sin bajar nada: las
  descargas están en caché.

### P-2 — Dockerizar

- **Dependencias del sistema:** `ffmpeg`/`ffprobe`, `unrar`, `whisper-cpp` y
  `tesseract` + `tesseract-langpack-spa`.
- **Cloudflare:** hoy el servicio abre el navegador del host (Zen/Firefox) y lee la
  cookie `cf_clearance` de su perfil (`infra/cloudflare.py`,
  `infra/browser_cookies.py`). Desde un contenedor no puede abrir ese navegador.
  Opción: montar el perfil de solo lectura y avisar para que la verificación se
  resuelva en el host.
- **Avisos de escritorio:** `notify-send` necesita el bus de sesión D-Bus del host.
- **Carpetas:**
  - la biblioteca (`/mnt/misflix`, NTFS vía `fuseblk`): montarla con el mismo uid
    para no romper permisos;
  - estado, caché y configuración (`~/.local/state/misflix`, `~/.cache/misflix`,
    `~/.config/misflix/.env`): como volúmenes.
- **GPU (opcional):** el OCR decodifica unos pocos fotogramas con `-hwaccel auto`;
  para usar VAAPI hay que pasar `/dev/dri`.
- **Servicio actual:** corre como servicio de usuario de systemd
  (`misflix subs install-service`). Falta decidir si el contenedor lo reemplaza.

### P-5 — Interfaz web de administración

- **Capas:** la web sería otra capa de presentación, como `cli/` y `ui/`. Habla con
  `core/services/` y no importa `infra/` (regla de `CLAUDE.md`). Lo que hoy se
  re-exporta para el CLI desde `core/services/` le sirve igual.
- **Stack cerrado:** el framework web, y el frontend si es aparte, se registran en
  `docs/DECISIONS.md` antes de agregarlos.
- **Cloudflare:** zona-leros y subdivx piden resolver la verificación en el navegador
  real del usuario. Si la web corre en esta máquina, puede avisar y esperar la cookie
  como hoy.
- **Portadas:** hoy se dibujan en la terminal con Kitty (`kitten icat`); en la web son
  imágenes normales.
- **Pasadas de subtítulos:** si la web lanza pasadas, el candado de una pasada a la vez
  (`flock` en `state_dir/subs.lock`) ya las coordina con el servicio.
- **Relación con P-2:** va de la mano con `P-2` (la web en un contenedor junto al servicio).
  La base compartida (P-3) ya está: PostgreSQL, ver `docs/DECISIONS.md` (2026-11-29).
- **Acceso:** si se abre a la red local, necesita autenticación.
