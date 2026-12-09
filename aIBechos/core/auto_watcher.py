"""
Monitor automático de carpeta.
Recorre la carpeta vigilada de forma recursiva (subcarpetas incluidas) y
detecta vídeo (identificado con TMDB), libros/cómics (identificados con
Google Books/ComicVine, ver core/book_identify.py) y, si
"auto_extract_archives" está activado en Ajustes, archivos comprimidos
(.zip/.7z/.rar/.tar, ver core/archive_extract.py) que descomprime antes de que
el siguiente ciclo de escaneo identifique lo que haya salido de ahí. Todo
lo identificado se renombra y se sube por FTP.

Excepciones manejadas:
  - Archivo no reconocido (ni vídeo, ni libro/cómic, ni comprimido) → ignorado silenciosamente
  - Ya procesado anteriormente → saltado
  - No identificable (TMDB/ComicVine/Google Books) → marcado como 'sin_resultados', notificado
  - FTP no configurado         → renombrado pero no subido, notificado
  - Archivo ya subido          → saltado
"""

import difflib
import json
import logging
import os
import re
import threading
import time
from pathlib import Path

from core.adult_content import adult_reason, looks_adult
from core.api_client import detect_episode, year_in_filename
from core.renamer import (build_name_for_media_info, rename_file,
                           is_video_file, is_book_file, is_comic_file, is_archive_file)
from core.ftp_client import FTPClient, _ftp_safe
from core.series_match import best_match
from core.ftp_categories import choose_category
from core.upload_slots import UploadSlotManager
from core.upload_progress import report as _report_upload_progress
from core.upload_progress import discard as _discard_upload_progress
from core.appdirs import app_data_dir
from core.applog import get_logger
from core.atomic_write import write_json_atomic
from core.path_key import canon_path


def _app_dir() -> Path:
    return app_data_dir()


#: Sufijos de descargas a medias: aunque empiecen como un vídeo, no se tocan.
_PARTIAL_SUFFIXES = (".part", ".partial", ".crdownload", ".download", ".tmp",
                     ".!qb", ".!ut", ".aria2", ".met", ".temp")
_SNIFF_MIN_BYTES = 50 * 1024 * 1024


def sniff_video_ext(path: Path) -> str | None:
    """Extensión de vídeo según los primeros bytes (".mkv", ".mp4", ".avi")
    para archivos SIN extensión de vídeo, o None. Real: aMule cortó el
    nombre largo de "La sociedad literaria y el pastel de piel de patata
    (...).BDrip.1080p.x264-A" y se comió el ".mkv": AutoWatcher lo
    ignoraba como "tipo no reconocido" y la solicitud no acababa nunca.
    Solo archivos grandes (lo pequeño es .nfo, .txt...). Nunca lanza."""
    try:
        name = path.name.lower()
        if name.endswith(_PARTIAL_SUFFIXES):
            return None
        if path.stat().st_size < _SNIFF_MIN_BYTES:
            return None
        with open(path, "rb") as f:
            head = f.read(12)
    except OSError:
        return None
    if head[:4] == bytes.fromhex("1a45dfa3"):
        return ".mkv"
    if head[4:8] == b"ftyp":
        return ".mp4"
    if head[:4] == b"RIFF" and head[8:12] == b"AVI ":
        return ".avi"
    return None


def _processed_db_path() -> Path:
    return _app_dir() / "auto_processed.json"


# Serializa TODAS las lecturas+escrituras de auto_processed.json, tanto las
# de AutoWatcher (_save_entry/_delete_entry) como las de la GUI para subidas
# manuales (core/app_files_core.py::_mark_auto_processed/_unmark_auto_processed/
# _cleanup_stale_uploading_marks, que importan este mismo lock) -- sin esto,
# dos hilos que hacen su propio leer-modificar-escribir sin coordinarse (p.ej.
# dos subidas manuales en paralelo terminando casi a la vez con "Subidas
# simultáneas" > 1, o una subida manual y AutoWatcher a la vez) pueden pisarse:
# el segundo en escribir parte de una lectura ya desactualizada y borra sin
# querer la marca que el primero acababa de guardar. Visto de verdad: archivos
# recién subidos a mano "reaparecían" como nuevos para AutoWatcher.
_DB_LOCK = threading.Lock()

_log = get_logger("aIBechos.auto", "auto_watcher.log", level=logging.DEBUG)


def mark_discarded(path: str) -> bool:
    """Marca *path* como "descartado" para que AutoWatcher lo deje en paz.

    La llama la GUI cuando el usuario quita una fila a mano ("este archivo
    no lo quiero"): sin esto el siguiente escaneo lo vuelve a detectar,
    dispara el evento "start" y la fila reaparece sola, con lo que quitarla
    se vuelve imposible.

    Vive aquí, y no dentro de la clase App, por dos razones: la GUI estaba
    duplicando el formato de las entradas y la lista de estados protegidos
    (dos sitios que tenían que cambiar a la vez sin que nada lo comprobara),
    y App no se puede instanciar en un test, así que el escritor no tenía
    NINGUNA cobertura -- solo la tenía el lector.

    Devuelve True si ha escrito la marca, False si no hacía falta porque el
    archivo ya tenía un estado protegido ("subido", "identificado_manual"...):
    esos ya hacen que el watcher lo ignore y llevan información que no
    conviene perder.
    """
    try:
        with _DB_LOCK:
            p = _processed_db_path()
            db = {}
            if p.exists():
                try:
                    db = json.loads(p.read_text(encoding="utf-8"))
                except Exception:
                    db = {}
            key = canon_path(path)
            if db.get(key, {}).get("status", "") in _PROTECTED_STATUSES:
                return False
            db[key] = {"status": "descartado", "new_name": "", "ts": time.time()}
            p.parent.mkdir(parents=True, exist_ok=True)
            write_json_atomic(p, db)
            _log.info("Descartado a mano desde la lista: %s", Path(path).name)
            return True
    except Exception:
        _log.warning("No se pudo marcar como descartado: %s", path, exc_info=True)
        return False

STABLE_WAIT  = 6    # segundos esperando que el archivo deje de crecer
DEFAULT_POLL = 10   # segundos entre escaneos (por defecto)

# Estados que solo escribe la GUI cuando el usuario interviene a mano
# (identificar, renombrar, subir manualmente -- ver
# core/app_files_core.py::_mark_auto_processed). AutoWatcher nunca debe pisarlos con un
# resultado propio: ver _mark(). "descomprimido" es la excepción -- lo
# escribe el propio AutoWatcher (_process_archive), pero necesita el mismo
# tratamiento: sin esto, un archivo comprimido con "Mantener original"
# configurado (no se mueve ni se borra) se detectaría y descomprimiría de
# nuevo en cada ciclo de escaneo.
# "adulto_omitido" va aquí (y no entre los estados que se reintentan) a
# propósito: no es un fallo de identificación que pueda arreglarse en el
# siguiente ciclo, es una decisión firme. Reintentarlo solo serviría para
# volver a intentar clasificar porno solo, que es justo lo que no se quiere.
# "en_cola_manual" lo escribe la GUI al encolar una tanda manual (ver
# App._reserve_manual_entries): el archivo ya tiene dueño hasta que la
# tanda lo sube o lo suelta (ver _unmark_auto_processed y
# _cleanup_stale_uploading_marks, que lo limpian).
_PROTECTED_STATUSES = ("subido", "renombrado", "identificado_manual", "subiendo", "duplicado",
                       "descomprimido", "descartado", "adulto_omitido", "en_cola_manual")

# Veces que se reintenta un archivo que falló por causas NO protegidas
# (sin_resultados, confianza insuficiente...) antes de dejarlo en paz.
# Sin este tope, _should_process borraba la marca y lo reprocesaba en CADA
# ciclo de escaneo, para siempre: visto de verdad con una película que
# sencillamente no existe en TMDB (una parodia), que acumuló >2000 entradas
# de log reintentándose cada 5-10 s, gastando cuota de la API y volviendo a
# aparecer en la lista de Archivos cada vez que el usuario la quitaba. Los
# fallos transitorios de verdad (TMDB caído, corte de red) se resuelven de
# sobra en los primeros intentos; a partir de ahí insistir no aporta nada.
# Renombrar el archivo cambia su clave y vuelve a empezar de cero.
_MAX_RETRY_ATTEMPTS = 3
#: Base de la espera entre reintentos de un archivo que falló (ver
#: _should_process): 1 min, 2 min, 4 min.
_RETRY_SPACING_SECONDS = 60

# Fragmentos (en minúsculas) que delatan "archivo bloqueado por otro
# proceso" en el mensaje de error de rename_file(), sea cual sea el SO:
# Windows (WinError 32, en español o inglés) o POSIX (EBUSY/EACCES).
_LOCKED_FILE_HINTS = (
    "32", "utilizado", "being used", "locked",
    "resource busy", "ebusy", "device or resource busy",
    "permission denied", "acceso denegado",
)


def tmdb_title_confidence(detected_title: str, result: dict) -> int:
    """Parecido (0-100) entre el título detectado y el resultado de TMDB,
    contra el título traducido Y el original: TMDB responde en es-ES, y
    "Promising Young Woman (2020)" contra "Una joven prometedora" daba 29 %
    y el modo automático la rechazaba siempre aunque fuese la correcta."""
    wanted = (detected_title or "").lower()
    best = 0.0
    for key in ("name", "title", "original_name", "original_title"):
        cand = (result.get(key) or "").lower()
        if cand:
            best = max(best, difflib.SequenceMatcher(None, wanted, cand).ratio())
    return round(best * 100)


def _upload_tick_due(last_pct, last_ts, pct, now,
                      pct_step: float = 0.01, min_interval_s: float = 2.0) -> bool:
    """¿Merece este tick de progreso un evento a la GUI? El callback de
    subida dispara por bloque (miles de ticks por archivo): reenviarlos
    todos saturaba el hilo principal con actualizaciones obsoletas -- la
    fila se quedaba congelada en "Renombrado" y la barra no avanzaba -- y
    encima frenaba la transferencia (cada reintento de entrega bloquea el
    worker). Se emite el primero, los que avancen >=1% y como mucho uno
    cada 2 s; el estado final lo da el evento "uploaded" (crítico, no se
    pierde). Pura, testeable. last_pct None = primer tick (siempre)."""
    try:
        if last_pct is None:
            return True
        if float(pct) - float(last_pct) >= pct_step:
            return True
        return (float(now) - float(last_ts)) >= min_interval_s
    except Exception:
        return True


class _AnyEvent:
    """Vista de solo lectura "alguno de estos Event está activo" -- para
    UploadSlotManager.acquire, que solo acepta un cancel_event."""

    def __init__(self, *events):
        self._events = events

    def is_set(self) -> bool:
        return any(e.is_set() for e in self._events)


class AutoWatcher:
    def __init__(self, folder: str, config, tmdb_client, ftp_client, on_event, on_file_event=None,
                 upload_slots=None, ftp_lock=None, ftp_factory=None,
                 comicvine_client=None, book_client=None, openlibrary_client=None):
        """
        on_event(tipo, mensaje)
          tipo: "info" | "ok" | "skip" | "error"
        on_file_event(path, tipo, **kwargs)
          tipos: "start" | "renamed" | "queued" | "uploading" | "uploaded" | "skip" | "error"
          | "slim_replaced" (tras subir con éxito la ligera de un reemplazo
          por adelgazamiento -- ver core/slim_pending.py)
          kwargs: new_name, progress, speed, size (bytes, solo en "uploaded" --
          ver _save_history_entry, necesario para que el historial/las
          estadísticas compartidas no cuenten esta subida como 0 B),
          remote_full (ruta completa en el servidor, solo en "uploaded"),
          heavy_remote_file (ruta del gordo borrado, solo en "slim_replaced"),
          added_by (quién lanzó el adelgazamiento, del pendiente --
          solo en "slim_replaced", para el ranking de adelgazadores),
          saved_bytes (gordo − ligera en bytes, solo en "slim_replaced")
        upload_slots: UploadSlotManager compartido con la subida manual de la
          GUI, para que "Subidas simultáneas" limite el total real entre
          ambos orígenes. Si no se pasa (uso standalone/tests), se crea uno
          propio — sigue limitando el modo automático consigo mismo.
        ftp_lock: candado compartido con quien sea que use *ftp_client* fuera
          de AutoWatcher (ver gui/app.py::App -- self._ftp_cmd_lock). Si no
          se pasa (uso standalone/tests), se crea uno propio -- pero entonces
          solo protege a AutoWatcher de sí mismo, no de otros usuarios
          concurrentes de la misma conexión.
        ftp_factory: fábrica sin argumentos para crear la conexión FTP
          DEDICADA de cada transferencia real (ver _upload_to_ftp) -- nunca
          self.ftp, que es solo para comandos ligeros de control. Por
          defecto crea una FTPClient() nueva de verdad; los tests pasan un
          MagicMock aquí para no abrir conexiones reales.
        comicvine_client/book_client/openlibrary_client: mismos
          ComicVineClient/GoogleBooksClient/OpenLibraryClient que usa la
          identificación manual (ver gui/app.py, core/book_identify.py).
          Opcionales -- si no se pasa ninguno de los que corresponda al tipo
          de archivo (comicvine_client para cómics; openlibrary_client y/o
          book_client para ebooks -- OpenLibrary es el proveedor PRINCIPAL,
          Google Books queda de apoyo automático), los archivos de ese tipo
          se detectan pero no se pueden identificar (ver _process).
        """
        self.folder             = Path(folder)
        self.config             = config
        self.tmdb               = tmdb_client
        self.ftp                = ftp_client
        self.comicvine          = comicvine_client
        self.book_client        = book_client
        self.openlibrary_client = openlibrary_client
        self.on_event           = on_event
        self.on_file_event      = on_file_event or (lambda *a, **kw: None)
        self.upload_slots       = upload_slots or UploadSlotManager(config)
        self._ftp_factory       = ftp_factory or FTPClient
        self.poll_interval      = int(config.get("poll_interval", DEFAULT_POLL))
        self._stop              = threading.Event()
        self._thread            = None
        self._processed         = self._load_db()
        self._in_progress       = set()
        # {clave: nº de reintentos ya gastados} -- puente entre
        # _should_process (que borra la entrada para reprocesar) y _mark
        # (que la vuelve a escribir), ver _MAX_RETRY_ATTEMPTS.
        self._pending_attempts  = {}
        # Claves "duplicado" ya reintentadas en esta sesión por ser la
        # ligera de un adelgazamiento pendiente (ver _should_process): una
        # vez por sesión, para no reprocesarlas en bucle si vuelven a salir
        # duplicadas.
        self._slim_dup_retried  = set()
        # Claves cuyo "Saltado (...)" ya se escribió en el log durante esta
        # sesión. Sin esto, _should_process escribía una línea por archivo ya
        # procesado en CADA ciclo de escaneo (80 archivos cada 10 s = 480
        # líneas/minuto): auto_watcher.log llegaba a los 2 MB de rotación en
        # unos 10 minutos y se llevaba por delante todo el historial útil
        # (subidas, errores, renombrados) justo cuando hacía falta para
        # diagnosticar algo. El motivo del salto no cambia entre ciclos, así
        # que con registrarlo una vez por archivo sobra.
        self._logged_skips      = set()
        # Reutilización de carpetas de serie ya existentes en el FTP (evita
        # crear una carpeta duplicada por idioma/nombre corto distinto)
        self._series_folder_cache = {}
        self._ftp_dir_cache       = {}
        # self.ftp es UNA conexión de control compartida por todos los hilos
        # de _process() (uno por archivo nuevo detectado en un mismo escaneo)
        # Y, normalmente, también con quien construya este AutoWatcher (ver
        # ftp_lock arriba); FTP es un protocolo secuencial sobre un único
        # socket, así que hay que serializar cualquier uso de self.ftp entre
        # TODOS esos hilos con el mismo candado, no solo entre los propios.
        self._ftp_lock = ftp_lock or threading.Lock()
        # {clave canónica: Event} de cada archivo que está subiendo o
        # esperando turno, para cancelarlo SOLO a él desde la GUI (ver
        # cancel_file). Antes la única cancelación era self._stop (parar el
        # automático entero): "Quitar y borrar" sobre una subida automática
        # no la paraba y seguía subiendo 23 min sin fila (real: La Odisea).
        self._skip_events = {}
        self._skip_lock   = threading.Lock()
        # Sustituciones web ya cogidas por una subida en curso ({clave del
        # pendiente: skip_event de esa subida}) y rutas remotas que se están
        # subiendo ahora mismo. Sin esto una misma petición se aplicó a DOS
        # archivos a la vez y el segundo borró en el servidor, como "viejo",
        # el que el primero aún estaba subiendo (real: La Odisea .mkv/.avi).
        self._claimed_requests = {}
        self._uploading_remote = set()

    def start(self):
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True, name="AutoWatcher")
        self._thread.start()

    def stop(self):
        self._stop.set()

    def cancel_file(self, path) -> bool:
        """Cancela la subida automática de *path* (en curso o esperando
        turno) sin parar el resto del modo automático. True si había una
        subida de ese archivo que cancelar."""
        try:
            key = canon_path(str(path))
        except Exception:
            return False
        with self._skip_lock:
            ev = self._skip_events.get(key)
        if ev is None:
            return False
        ev.set()
        _log.info("Subida cancelada a mano: %s", Path(str(path)).name)
        return True

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    # ── Bucle principal ────────────────────────────────────────────────────────

    def _loop(self):
        _log.info("=== AutoWatcher iniciado | carpeta: %s | poll: %ss ===", self.folder, self.poll_interval)
        try:
            self.on_event("info", f"Modo automático activo — vigilando: {self.folder}")
        except Exception:
            # Sin este try/except, un fallo aquí (antes incluso de entrar
            # en el bucle) mataba el hilo en silencio: el botón ya se había
            # puesto en "Detener" (ver App._toggle_auto, que lo actualiza
            # justo después de start(), sin esperar a que el hilo
            # sobreviva su primera línea) y se quedaba así para siempre,
            # aunque el modo automático llevara muerto desde el primer
            # instante -- mismo patrón que ya se aplicó al bucle de abajo.
            _log.exception("Error inesperado al avisar del arranque de AutoWatcher")
        while not self._stop.is_set():
            try:
                self._scan()
            except Exception as e:
                _log.exception("Error inesperado en _scan")
                self.on_event("error", f"Error en escaneo: {e}")
            self._stop.wait(self.poll_interval)
        _log.info("=== AutoWatcher detenido ===")
        self.on_event("info", "Modo automático detenido")

    def _iter_watch_files(self):
        """Recorre self.folder de forma recursiva (subcarpetas incluidas),
        excluyendo cualquier subcarpeta llamada "procesados" a cualquier
        profundidad -- ahí es donde acaban los archivos ya subidos o
        descomprimidos (ver acción post-proceso en _upload_to_ftp/
        _process_archive); sin esta exclusión, cada escaneo los volvería a
        ver y reprocesar."""
        for dirpath, dirnames, filenames in os.walk(self.folder):
            dirnames[:] = [d for d in dirnames if d != "procesados"]
            for name in filenames:
                yield Path(dirpath) / name

    def _log_skip_once(self, key: str, reason: str, name: str):
        """Escribe "Saltado (motivo): archivo" solo la primera vez que ese
        archivo se salta por ese motivo (ver _logged_skips). Si el motivo
        cambia (p. ej. "en proceso" -> "subido") vuelve a registrarse, que
        eso sí es información nueva."""
        mark = (key, reason)
        if mark in self._logged_skips:
            return
        self._logged_skips.add(mark)
        _log.debug("Saltado (%s): %s", reason, name)

    def _is_pending_slim_light(self, key: str, name: str) -> bool:
        """¿Es *name* (en la carpeta de *key*) la ligera de un gordo con
        adelgazamiento pendiente? Solo una vez por sesión por archivo."""
        if key in self._slim_dup_retried:
            return False
        try:
            from core.slim_pending import pending_for_local_file
            return pending_for_local_file(Path(key).parent / name) is not None
        except Exception:
            return False

    def _should_process(self, key: str, name: str) -> bool:
        """Comprueba _in_progress/_processed y decide si *key* debe
        procesarse ahora -- mismo criterio para vídeo/libro/cómic
        (_process) y para archivos comprimidos (_process_archive).
        La clave se unifica a canónica (ver core/path_key.py,
        idempotente) porque no todos los llamadores la traen ya así."""
        try:
            key = canon_path(key)
        except Exception:
            pass
        if key in self._in_progress:
            self._log_skip_once(key, "en proceso", name)
            return False
        if key in self._processed:
            status = self._processed[key].get("status", "")
            if status == "duplicado" and self._is_pending_slim_light(key, name):
                # Ligera de un adelgazamiento pendiente que se omitió como
                # "ya existe" (antes de v2.2.5 el reemplazo no subía si la
                # ligera se llamaba igual que el gordo). Real: "DC Liga de
                # supermascotas" 2.07 GB, bajada el 23/11 y "duplicado"
                # para siempre; el siguiente 🪶 la veía en completados de
                # aMule y no hacía nada. Se reprocesa: ahora reemplaza.
                self._slim_dup_retried.add(key)
                _log.info("Reprocesando ligera de un adelgazamiento pendiente "
                          "(estaba como duplicado): %s", name)
                del self._processed[key]
                self._delete_entry(key)
                return True
            if status in _PROTECTED_STATUSES:
                # "renombrado", "identificado_manual" y "subiendo" los
                # escribe la GUI cuando el usuario renombra/identifica/sube
                # el archivo a mano (ver _mark_auto_processed) — justamente
                # para que el watcher lo deje en paz. Si se reprocesara
                # aquí, este hilo competiría por el mismo archivo con la
                # acción manual del usuario: desde renombrarlo de nuevo
                # mientras está abierto para subir ("WinError 32: en uso
                # por otro proceso" en bucle) hasta pisar el estado
                # "Listo"/"Omitido" o interrumpir una subida en marcha si
                # el modo automático se activa a mitad. "subiendo" se
                # quita solo si la subida manual no termina bien (ver
                # _unmark_auto_processed), así que no se queda bloqueado
                # para siempre si algo falla o se cierra la app a medias.
                # "duplicado" (detectado por find_duplicate, ver más abajo)
                # y "descomprimido" (ver _process_archive) son estados
                # deliberados, no un fallo -- sin esto en la lista, cada
                # escaneo lo trataba como "hay que reintentar" y volvía a
                # detectar/marcar el mismo resultado sin parar (visto de
                # verdad con Dr. Stone 4x32, que "reaparecía" cada vez que
                # se activaba el automático).
                self._log_skip_once(key, status, name)
                return False
            # Estado no exitoso (fallo del propio AutoWatcher) → reprocesar,
            # pero solo unas cuantas veces (ver _MAX_RETRY_ATTEMPTS): hay
            # archivos que NUNCA van a identificarse (un título que no existe
            # en TMDB), y reintentarlos en cada ciclo era un bucle infinito.
            attempts = self._processed[key].get("attempts", 0)
            if attempts >= _MAX_RETRY_ATTEMPTS:
                # Tras actualizar el filtro italiano, un archivo con baja_confianza
                # previo (3 intentos) debe poder reintentarse si sigue en la carpeta
                # y ha pasado un tiempo prudencial, en vez de quedar bloqueado para siempre
                ts = float(self._processed[key].get("ts", 0) or 0)
                if ts and (time.time() - ts) < 24 * 3600:
                    self._log_skip_once(key, f"{status}, {attempts} intentos agotados", name)
                    return False
                _log.info("Reintentando tras 24h pese a intentos agotados (filtro actualizado): %s", name)
            else:
                # Espera creciente entre reintentos (1, 2, 4 min): antes se
                # reintentaba en el ciclo siguiente y los 3 intentos se
                # gastaban en 20 s con la misma búsqueda y el mismo
                # resultado (real: "El emperador y sus locuras", 3 veces
                # "sin resultados" en 22 s y luego 24 h parado).
                ts = float(self._processed[key].get("ts", 0) or 0)
                wait = _RETRY_SPACING_SECONDS * (2 ** attempts)
                if ts and (time.time() - ts) < wait:
                    self._log_skip_once(key, f"{status}, reintento en espera", name)
                    return False
                _log.info("Reprocesando (estado anterior=%s, intento %d/%d): %s",
                          status, attempts + 1, _MAX_RETRY_ATTEMPTS, name)
            # La cuenta de intentos NO se borra con la entrada -- se lleva al
            # siguiente _mark() (ver _pending_attempts), o el contador se
            # reiniciaría solo y el tope no serviría de nada.
            self._pending_attempts[key] = attempts + 1
            del self._processed[key]
            self._delete_entry(key)
        return True

    def _scan(self):
        if not self.folder.exists():
            _log.error("Carpeta no encontrada: %s", self.folder)
            self.on_event("error", f"Carpeta vigilada no encontrada: {self.folder}")
            return

        # Recargar DB de disco para incluir archivos marcados por la UI manual
        self._processed.update(self._load_db())

        extract_enabled = bool(self.config.get("auto_extract_archives", False))
        media_items   = []
        archive_items = []
        for item in sorted(self._iter_watch_files()):
            if self._stop.is_set():
                break
            path_str = str(item)
            if is_video_file(path_str) or is_book_file(path_str):
                media_items.append(item)
            elif extract_enabled and is_archive_file(path_str):
                archive_items.append(item)
            elif self._restore_video_ext(item):
                pass   # renombrado con su extensión: entra en el próximo ciclo
            else:
                _log.debug("Ignorando (tipo no reconocido): %s", item.name)

        _log.debug("Scan: %d archivo(s) de vídeo/libro/cómic, %d comprimido(s) | in_progress=%d | processed=%d",
                   len(media_items), len(archive_items), len(self._in_progress), len(self._processed))

        for item in media_items:
            # Clave canónica (ver core/path_key.py): os.walk puede traer
            # otra caja que la marca que dejó la GUI para el MISMO archivo
            # y sin esto no casan (duplicados, carreras).
            key = canon_path(str(item))
            if not self._should_process(key, item.name):
                continue
            _log.info("NUEVO ARCHIVO DETECTADO: %s", item.name)
            self.on_event("info", f"Nuevo archivo detectado: {item.name}")
            self._in_progress.add(key)
            # Turno de subida reservado AQUÍ, en el bucle de _scan() -- de un
            # solo hilo, así que el orden queda fijado sin ninguna carrera
            # posible. Se probó reservarlo dentro de _process(), justo antes
            # del evento "start" de cada hilo, pensando que así seguiría el
            # orden real de la tabla -- pero la propia espera de estabilidad
            # (STABLE_WAIT) no dura EXACTAMENTE lo mismo para archivos reales
            # (la E/S de disco varía), así que dos hilos lanzados casi a la
            # vez podían terminarla en cualquier orden: visto de verdad,
            # un archivo detectado 4º subió antes que uno detectado 3º.
            # Aquí, en cambio, no hay hilos todavía -- el orden es el de
            # media_items (ya ordenado más arriba), sin más.
            ticket = self.upload_slots.reserve_ticket()
            threading.Thread(
                target=self._process, args=(item, ticket), daemon=True
            ).start()

        for item in archive_items:
            key = canon_path(str(item))
            if not self._should_process(key, item.name):
                continue
            # No reserva turno de "Subidas simultáneas" -- un archivo
            # comprimido no se sube él mismo, solo se descomprime.
            _log.info("ARCHIVO COMPRIMIDO DETECTADO: %s", item.name)
            self.on_event("info", f"Archivo comprimido detectado: {item.name}")
            self._in_progress.add(key)
            threading.Thread(
                target=self._process_archive, args=(item,), daemon=True
            ).start()

    def _restore_video_ext(self, item: Path) -> bool:
        """Si *item* es un vídeo con la extensión perdida (ver
        sniff_video_ext), lo renombra añadiéndola y True. Espera a que
        el tamaño no cambie; si el destino ya existe, no hace nada."""
        ext = sniff_video_ext(item)
        if not ext:
            return False
        target = item.with_name(item.name + ext)
        # El destino antes que _is_stable: esa espera de segundos, en
        # cada ciclo y para siempre, por un archivo que no se va a tocar.
        if target.exists() or not self._is_stable(item):
            return False
        try:
            item.rename(target)
        except OSError as e:
            _log.warning("No se pudo añadir la extensión %s a %s: %s", ext, item.name, e)
            return False
        _log.info("Archivo sin extensión reconocido como vídeo, renombrado: %s", target.name)
        self.on_event("info", f"Sin extensión, es un vídeo: se le añade {ext} ({target.name})")
        return True

    def _is_stable(self, path: Path) -> bool:
        """Comprueba que el tamaño no cambia en STABLE_WAIT segundos."""
        try:
            s1 = path.stat().st_size
            if s1 == 0:
                return False
            time.sleep(STABLE_WAIT)
            s2 = path.stat().st_size
            return s1 == s2 and s2 > 0
        except OSError:
            return False

    def _apply_post_process_action(self, path: Path):
        """Acción post-proceso configurada ("auto_action" en Ajustes) --
        compartida entre una subida de vídeo/libro/cómic exitosa
        (_upload_to_ftp) y una descompresión exitosa (_process_archive):
        mantener el archivo, moverlo a la subcarpeta "procesados", o
        eliminarlo."""
        action = self.config.get("auto_action", "Mantener original")
        _log.debug("Acción post-proceso: %s", action)
        if action == "Mover a subcarpeta 'procesados'":
            try:
                dest_dir = path.parent / "procesados"
                dest_dir.mkdir(exist_ok=True)
                import shutil
                shutil.move(str(path), str(dest_dir / path.name))
                _log.info("Movido a procesados: %s", path.name)
            except Exception as e:
                _log.error("No se pudo mover: %s", e)
                self.on_event("skip", f"No se pudo mover archivo: {e}")
        elif action == "Eliminar original":
            try:
                if path.exists():
                    path.unlink()
                    _log.info("Eliminado: %s", path.name)
            except Exception as e:
                _log.error("No se pudo eliminar: %s", e)
                self.on_event("skip", f"No se pudo eliminar archivo: {e}")

    def _process_archive(self, path: Path):
        """Descomprime un archivo comprimido encontrado en la carpeta
        vigilada (ver "auto_extract_archives" en Ajustes) -- a diferencia
        de _process, no reserva turno de "Subidas simultáneas": un archivo
        comprimido no se sube él mismo, solo se descomprime. El contenido
          extraído queda como una carpeta hermana normal (ver
          core/archive_extract.py); el SIGUIENTE ciclo de escaneo recursivo
          lo descubre solo -- incluidos archivos comprimidos anidados dentro,
          que se resuelven en ciclos sucesivos sin ninguna lógica especial de
          recursión-de-extracción."""
        key = canon_path(str(path))
        _log.info("--- Descomprimiendo: %s ---", path.name)
        try:
            if not self._is_stable(path):
                _log.warning("Archivo inestable o vacío, descartado: %s", path.name)
                return
            if not path.exists():
                _log.warning("Archivo desaparecido tras espera: %s", path.name)
                return
            if self._load_db().get(key, {}).get("status", "") in _PROTECTED_STATUSES:
                _log.info("Abandonando: %s ya se gestionó mientras se esperaba", path.name)
                return

            from core.archive_extract import extract_archive
            ok, msg = extract_archive(path)
            if not ok:
                _log.error("No se pudo descomprimir %s: %s", path.name, msg)
                self.on_event("error", f"No se pudo descomprimir {path.name}: {msg}")
                self._mark(key, "error_descomprimir")
                return

            _log.info("Descomprimido OK: %s -> %s", path.name, msg)
            self.on_event("ok", f"Descomprimido: {path.name}")
            self._mark(key, "descomprimido")
            self._apply_post_process_action(path)
        except Exception as e:
            _log.exception("Error inesperado descomprimiendo: %s", path.name)
            self.on_event("error", f"Error inesperado descomprimiendo {path.name}: {e}")
        finally:
            self._in_progress.discard(key)

    def _media_info_from_origin(self, path, detected: dict):
        """MediaInfo de la ficha apuntada al lanzar la descarga de *path*
        (core/download_origin.py), o None si no se apuntó o falla TMDB --
        entonces se identifica como siempre. Real: "DragonBall Daima
        1x10(Castellano).mp4" (todo junto) no lo encontraba TMDB al subirlo
        aunque se había elegido buscando Dragon Ball Daima 1x10."""
        try:
            from core.download_origin import find
            o = find(path.name, detected)
            if not o:
                return None
            kind = o.get("media_type")
            details = (self.tmdb.get_tv_details(o["tmdb_id"]) if kind == "tv"
                       else self.tmdb.get_movie_details(o["tmdb_id"]))
            if not isinstance(details, dict) or not details.get("id"):
                return None
            genre_ids = [g.get("id") for g in (details.get("genres") or [])
                         if isinstance(g, dict) and g.get("id") is not None]
            result = dict(details, media_type=kind, genre_ids=genre_ids)
            info = self.tmdb.build_media_info(result, season=o.get("season"), episode=o.get("episode"))
            _log.info("Identificado por la descarga que lanzó la app: %s -> %s (tmdb %s)%s",
                      path.name, info.title, info.tmdb_id,
                      f" {info.season}x{info.episode:02d}" if kind == "tv" and info.episode is not None else "")
            self.on_event("info", f"Ya se sabía qué es (lo eligió la app): {path.name} → {info.title}")
            return info
        except Exception as e:
            _log.warning("No se pudo usar el origen apuntado de %s (%s); se identifica como siempre",
                         path.name, e)
            return None

    @staticmethod
    def _only_series_if_episode(results, media_type, season, episode, path=None):
        """Un archivo con numeración de capítulo (2x41) es un capítulo de
        SERIE: las películas de *results* no valen aunque el título se
        parezca (real: "2x41 - Patata bollente (...) by animehunter.mkv" se
        subió como la película "La patata caliente (1979)" con un 73%)."""
        if not results or media_type != "tv" or not season or not episode:
            return results
        tv = [r for r in results if r.get("media_type", "tv") == "tv"]
        if len(tv) < len(results):
            _log.debug("Descartadas %d película(s) para un capítulo %sx%s: %s",
                       len(results) - len(tv), season, episode,
                       getattr(path, "name", path))
        return tv

    def _try_ai_fallback(self, path: Path, detected: dict):
        """Igual que en gui/app.py::_try_ai_fallback -- último recurso
        cuando TMDB no encuentra nada con el título limpiado localmente. Solo
        aprende (persiste) los términos nuevos si de verdad ayudan a
        encontrar resultado, para no contaminar la lista con un despiste de
        la IA. Devuelve (results, detected) o None."""
        if not self.config.get("ai_fallback_enabled"):
            return None
        api_key = self.config.get("ai_api_key", "")
        if not api_key:
            return None
        from core.ai_title_fallback import guess_title_via_ai, resolve_model
        stem = re.sub(r"\.[a-zA-Z0-9]{2,4}$", "", path.name)
        ai_result = guess_title_via_ai(stem, api_key, model=resolve_model(self.config))
        if not ai_result:
            return None
        retry_detected = detect_episode(path.name, extra_junk_terms=ai_result["junk_tokens"])
        if not retry_detected.get("title"):
            return None
        retry_media_type = retry_detected.get("media_type", "tv")
        if retry_media_type == "tv":
            raw = self.tmdb.search_tv(retry_detected["title"])
            retry_results = [dict(r, media_type="tv") for r in raw]
        else:
            raw = self.tmdb.search_movie(retry_detected["title"])
            retry_results = [dict(r, media_type="movie") for r in raw]
        if not retry_results:
            retry_results = self.tmdb.search_multi(retry_detected["title"])
        if not retry_results:
            return None
        from core.learned_terms import add_learned_terms
        add_learned_terms(ai_result["junk_tokens"])
        _log.info("Fallback de IA aprendio terminos nuevos tras %s: %s",
                   path.name, ai_result["junk_tokens"])
        return retry_results, retry_detected

    # ── Procesado de un archivo ────────────────────────────────────────────────

    def _process(self, path: Path, ticket: int = None):
        # Clave canónica (ver core/path_key.py): el Path que llega del
        # escaneo puede traer otra caja que la marca que dejó la GUI para
        # el MISMO archivo -- la identidad va por canon, el disco por path.
        key = canon_path(str(path))
        _log.info("--- Procesando: %s ---", path.name)
        # El ticket ya viene reservado desde _scan() (de un solo hilo, sin
        # ninguna carrera). El finally de más abajo libera el ticket en
        # CUALQUIER salida de esta función (return normal o excepción) que
        # no haya llegado a entregárselo a _upload_to_ftp() -- que a partir
        # de la entrega pasa a ser el único responsable de liberarlo (ver su
        # propio try/finally) -- así que las salidas tempranas de aquí abajo
        # (archivo inestable, desaparecido, o ya gestionado a mano) no
        # necesitan liberarlo cada una por su cuenta.
        ticket_handed_off = False
        try:
            # Esperar a que el archivo deje de crecer (en este hilo, no en _scan)
            _log.debug("Esperando estabilidad (%ss): %s", STABLE_WAIT, path.name)
            if not self._is_stable(path):
                _log.warning("Archivo inestable o vacío, descartado: %s", path.name)
                self._in_progress.discard(key)
                return
            # Verificar que el archivo sigue existiendo tras la espera
            if not path.exists():
                _log.warning("Archivo desaparecido tras espera: %s", path.name)
                self.on_event("skip", f"Archivo desaparecido tras espera: {path.name}")
                self._in_progress.discard(key)
                return
            _log.debug("Archivo estable (%.1f MB): %s", path.stat().st_size / 1024**2, path.name)

            # Si mientras se esperaba la estabilidad (6s) -- o en un reintento
            # ya en marcha desde un ciclo de escaneo anterior -- el usuario
            # identificó este archivo a mano desde la GUI, no hay que ni
            # empezar a re-detectarlo. _mark() ya evita que el resultado
            # propio de este hilo LLEGUE A PERSISTIRSE, pero sin este chequeo
            # el evento de "Confianza insuficiente"/etc. se sigue disparando
            # igual, y la fila vuelve a verse "Omitido" un instante de más --
            # visto de verdad: hacía falta identificar el mismo archivo a
            # mano DOS veces para que la tabla dejara de parpadear.
            if self._load_db().get(key, {}).get("status", "") in _PROTECTED_STATUSES:
                _log.info("Abandonando proceso: %s ya se gestionó a mano mientras se esperaba", path.name)
                self._in_progress.discard(key)
                return

            # Contenido para adultos: fuera del automático, siempre.
            # detect_episode() tira "Xxx"/"A Porn Parody"/el reparto como
            # basura del nombre, así que a partir de aquí esa señal ya no
            # existe y lo que queda ("Star Wars") se parece peligrosamente a
            # títulos legítimos. Caso real: dos parodias porno archivadas en
            # /datos2/seriespeques/ por casar con una serie preescolar.
            # Se marca con estado protegido para que no se reintente en
            # bucle; el usuario decide a mano qué hacer con él.
            if looks_adult(path.name):
                motivo = adult_reason(path.name)
                _log.warning("Contenido adulto detectado (%s), fuera del automático: %s",
                             motivo, path.name)
                self.on_event("skip", f"Contenido adulto ({motivo}), no se clasifica solo: {path.name}")
                self.on_file_event(str(path), "skip",
                                    reason=f"Contenido para adultos detectado ({motivo}). "
                                           f"Clasifícalo a mano para que no acabe en una carpeta equivocada.")
                self._mark(key, "adulto_omitido")
                return

            self.on_file_event(str(path), "start")
            self.on_event("info", f"Identificando: {path.name}")

            is_book  = is_book_file(str(path))
            is_comic = is_comic_file(str(path)) if is_book else False

            # 1. Detección local (patrones de nombre) -- folder_hint: apoyo
            # para series/mangas cuyos capítulos vienen numerados a secas y
            # el nombre real está puesto en la carpeta que los contiene (ver
            # core/api_client.py::detect_episode).
            detected = detect_episode(path.name, is_book=is_book, is_comic=is_comic,
                                       folder_hint=path.parent.name)
            _log.debug("Detección local: %s", detected)
            # Descarga que eligió la propia app: ya se sabe qué es (ver
            # core/download_origin.py), no hay que adivinarlo por el nombre.
            origin_info = None if is_book else self._media_info_from_origin(path, detected)
            if not detected.get("title") and origin_info is None:
                _log.warning("Sin patrón reconocible: %s", path.name)
                self.on_event("skip", f"No identificado (sin patrón): {path.name}")
                self.on_file_event(str(path), "skip",
                                    reason="No se reconoció ningún patrón de serie/película en el nombre del archivo")
                self._mark(key, "no_identificado")
                return

            season  = detected.get("season")
            episode = detected.get("episode")
            min_conf = int(self.config.get("min_confidence", 70))

            if is_book:
                # 2. Identificación vía ComicVine (cómics) u OpenLibrary con
                # Google Books de apoyo (ebooks de texto) -- misma lógica
                # exacta que el panel manual de Archivos (incluida la
                # traducción de título vía IA + caché para ComicVine), ver
                # core/book_identify.py.
                if is_comic and self.comicvine is None:
                    _log.warning("Sin cliente de ComicVine configurado: %s", path.name)
                    self.on_event("skip", f"Sin cliente de ComicVine configurado: {path.name}")
                    self.on_file_event(str(path), "skip", reason="AutoWatcher no tiene configurado ComicVine")
                    self._mark(key, "sin_resultados")
                    return
                if not is_comic and self.openlibrary_client is None and self.book_client is None:
                    _log.warning("Sin cliente de OpenLibrary/Google Books configurado: %s", path.name)
                    self.on_event("skip", f"Sin cliente de OpenLibrary/Google Books configurado: {path.name}")
                    self.on_file_event(str(path), "skip",
                                        reason="AutoWatcher no tiene configurado OpenLibrary/Google Books")
                    self._mark(key, "sin_resultados")
                    return
                from core.book_identify import identify_book_or_comic
                result = identify_book_or_comic(
                    detected, is_comic, self.comicvine, self.book_client,
                    openlibrary_client=self.openlibrary_client,
                    ai_fallback_enabled=bool(self.config.get("ai_fallback_enabled")),
                    ai_api_key=self.config.get("ai_api_key", ""),
                    ai_model=str(self.config.get("ai_model", "") or "").strip())
                if result.error:
                    _log.warning("%s: %s (%r)", result.error, path.name, result.used_query)
                    self.on_event("skip", f"{result.error}: {path.name}")
                    self.on_file_event(str(path), "skip", reason=result.error)
                    self._mark(key, "sin_resultados")
                    return
                confidence = result.confidence
                _log.debug("%s match | confianza=%d%% (mín=%d%%)",
                           "ComicVine" if is_comic else (result.provider or "libro"), confidence, min_conf)
                if min_conf > 0 and confidence < min_conf:
                    _log.warning("Confianza insuficiente (%d%% < %d%%): %s", confidence, min_conf, path.name)
                    self.on_event("skip", f"Confianza insuficiente ({confidence}% < {min_conf}%): {path.name}")
                    self.on_file_event(str(path), "skip",
                                        reason=f"Confianza insuficiente ({confidence}% < {min_conf}%)")
                    self._mark(key, "baja_confianza")
                    return
                media_info = result.media_info
            elif origin_info is not None:
                media_info = origin_info
                season, episode = media_info.season, media_info.episode
                confidence = 100
            else:
                # 2. Búsqueda TMDB
                lang = self.config.get("language", "es-ES")
                media_type = detected.get("media_type", "tv")
                _log.debug("Buscando en TMDB: '%s' (tipo=%s, lang=%s)", detected["title"], media_type, lang)
                # media_type no era solo para el log: se le pasa a la
                # búsqueda para que los resultados de ESE tipo vayan
                # primero (ver TMDBClient.search_multi). Antes mandaba la
                # popularidad y "Amadeus 1x05" se identificaba como la
                # película "Amadeus (1984)".
                results = self._only_series_if_episode(
                    self.tmdb.search_multi(detected["title"], prefer_type=media_type,
                                           year=year_in_filename(path.name)),
                    media_type, season, episode, path)
                if not results:
                    # Intentar búsqueda alternativa con template por serie
                    from core.amule_search import build_amule_query
                    series_patterns = self.config.get("series_search_patterns")
                    if series_patterns and detected["title"] in series_patterns:
                        alt_query = build_amule_query(
                            detected["title"],
                            season,
                            episode,
                            templates=series_patterns,
                            prefers_castellano=True
                        )
                        if alt_query and alt_query != detected["title"]:
                            _log.debug("Usando query alternativa del patrón de serie: '%s'", alt_query)
                            # Usar el template para TMDB search
                            if media_type == "tv":
                                raw = self.tmdb.search_tv(alt_query)
                                results = [dict(r, media_type="tv") for r in raw]
                            else:
                                raw = self.tmdb.search_movie(alt_query)
                                results = [dict(r, media_type="movie") for r in raw]
                            if results:
                                _log.debug("Query alternativa exitosa (patrón de serie)")
                            else:
                                _log.debug("Query alternativa falló (patrón de serie)")

                    # Intentar búsqueda específica (original)
                    if media_type == "tv":
                        raw = self.tmdb.search_tv(detected["title"])
                        results = [dict(r, media_type="tv") for r in raw]
                    else:
                        raw = self.tmdb.search_movie(detected["title"])
                        results = [dict(r, media_type="movie") for r in raw]

                if not results:
                    fallback = self._try_ai_fallback(path, detected)
                    if fallback:
                        results, detected = fallback
                        media_type = detected.get("media_type", media_type)
                        season    = detected.get("season")
                        episode   = detected.get("episode")
                        results = self._only_series_if_episode(
                            results, media_type, season, episode, path)

                if not results:
                    _log.warning("Sin resultados TMDB para: %s", path.name)
                    self.on_event("skip", f"Sin resultados TMDB: {path.name}")
                    self.on_file_event(str(path), "skip",
                                        reason=f"Sin resultados en TMDB para '{detected['title']}'")
                    self._mark(key, "sin_resultados")
                    return

                result = results[0]

                # Comprobar confianza mínima
                result_title = (result.get("name", "") or result.get("title", "")).lower()
                confidence = tmdb_title_confidence(detected["title"], result)
                _log.debug("TMDB match: '%s' | confianza=%d%% (mín=%d%%)", result_title, confidence, min_conf)
                if min_conf > 0 and confidence < min_conf:
                    _log.warning("Confianza insuficiente (%d%% < %d%%): %s → '%s'",
                                 confidence, min_conf, path.name, result_title)
                    self.on_event("skip",
                        f"Confianza insuficiente ({confidence}% < {min_conf}%): {path.name} → '{result_title}'")
                    self.on_file_event(str(path), "skip",
                                        reason=f"Confianza insuficiente ({confidence}% < {min_conf}%) con '{result_title}'")
                    self._mark(key, "baja_confianza")
                    return

                media_info = self.tmdb.build_media_info(result, season=season, episode=episode)
                # build_media_info pasa la numeración absoluta del anime
                # (2x129) a la de TMDB (2x67): seguir con la corregida.
                if getattr(media_info, "media_type", "") == "tv" and media_info.episode is not None:
                    season, episode = media_info.season, media_info.episode

                # Enriquecer con info de episodio si es serie
                if media_info.media_type == "tv" and season and episode:
                    try:
                        ep_info = self.tmdb.get_episode_info(media_info.tmdb_id, season, episode)
                        if ep_info.get("name"):
                            from dataclasses import replace
                            media_info = replace(media_info, episode_title=ep_info["name"])
                    except Exception:
                        pass

            # 3. Construir nuevo nombre
            templates = {k: self.config.get(k, "") for k in (
                "movie_template", "anime_template", "comic_template",
                "libro_template", "tv_template")}
            new_name = build_name_for_media_info(media_info, path.suffix, templates)
            _log.debug("Nuevo nombre calculado: '%s'", new_name)
            if not new_name:
                _log.error("No se pudo construir nombre para: %s", path.name)
                self.on_event("skip", f"No se pudo construir el nombre: {path.name}")
                self.on_file_event(str(path), "error",
                                    reason="No se pudo construir el nombre con la plantilla configurada")
                self._mark(key, "error_nombre")
                return

            # 4. Renombrar en origen (opcional — "Renombrar archivos en
            # origen" en Ajustes). Con reintentos si el archivo está
            # bloqueado por otro proceso (típico en Windows — WinError 32 —
            # pero también se cubren los equivalentes de macOS/Linux, donde
            # esto es mucho más raro porque POSIX permite renombrar archivos
            # abiertos, salvo en discos de red con locks o permisos).
            rename_local = self.config.get("rename_local", True)
            if rename_local:
                ok, result_path = False, ""
                for _attempt in range(4):
                    ok, result_path = rename_file(str(path), new_name)
                    if ok:
                        break
                    _is_locked = any(s in str(result_path).lower() for s in _LOCKED_FILE_HINTS)
                    _log.warning("Rename intento %d falló: %s | locked=%s", _attempt + 1, result_path, _is_locked)
                    if _is_locked and _attempt < 3:
                        self.on_event("info", f"Archivo en uso, reintentando ({_attempt+1}/3): {path.name}")
                        time.sleep(8)
                    else:
                        break
                if not ok:
                    _log.error("Rename fallido definitivamente: %s → %s", path.name, result_path)
                    self.on_event("error", f"Error al renombrar {path.name}: {result_path}")
                    # new_name/media_info/confidence también aquí: aunque el
                    # renombrado en disco falló, el usuario puede querer
                    # resolverlo a mano (p.ej. el destino "Ya existe" porque
                    # se detectó mal el episodio) — sin esto la entrada se
                    # quedaba sin info de TMDB y no se podía hacer nada con
                    # ella desde la GUI salvo buscarla de cero otra vez.
                    self.on_file_event(str(path), "error", new_name=new_name,
                                        media_info=media_info, confidence=confidence,
                                        reason=f"Error al renombrar: {result_path}")
                    is_collision = result_path.startswith("Ya existe:")
                    self._mark(key, "error_rename_existe" if is_collision else "error_rename")
                    return
                _log.info("Renombrado OK: %s → %s", path.name, new_name)
                new_path = result_path
                self.on_event("info", f"Renombrado → {new_name}")
            else:
                _log.info("Renombrado en origen desactivado, se mantiene el nombre en disco: %s", path.name)
                new_path = str(path)
            self.on_file_event(str(path), "renamed", new_name=new_name,
                                media_info=media_info, confidence=confidence,
                                renamed_on_disk=rename_local)

            # Registrar el nuevo path en _in_progress INMEDIATAMENTE para que el
            # siguiente scan no lo detecte como un archivo nuevo y lance un segundo hilo.
            # Canónico como key (ver core/path_key.py): _in_progress solo se
            # compara contra claves canónicas.
            new_key = canon_path(new_path)
            if new_key != key:
                self._in_progress.add(new_key)
                _log.debug("Nuevo path protegido en _in_progress: %s", Path(new_key).name)

            def _mark_both(status, **kw):
                """Marca original y nuevo path en processed y libera _in_progress."""
                self._mark(key, status, **kw)
                if new_key != key:
                    self._mark(new_key, status, **kw)

            def _discard_both():
                self._in_progress.discard(key)
                if new_key != key:
                    self._in_progress.discard(new_key)

            # 5. Subir por FTP (serializado: self.ftp es una única conexión
            # compartida por todos los hilos, ver _upload_to_ftp)
            ticket_handed_off = True
            self._upload_to_ftp(key, new_name, media_info, season, new_path, _mark_both, _discard_both, ticket,
                                original_name=path.name)

        except Exception as e:
            _log.exception("Error inesperado procesando: %s", path.name)
            self.on_event("error", f"Error inesperado ({path.name}): {e}")
            self._in_progress.discard(key)
        finally:
            if ticket is not None and not ticket_handed_off:
                self.upload_slots.release_ticket_unused(ticket)

    def _get_speed_limit_kbs(self) -> int:
        """Límite de velocidad configurado, en KB/s (0 = sin límite). Se relee
        en cada llamada para poder cambiarlo en caliente durante una subida
        larga, igual que en la subida manual."""
        try:
            mbs = float(self.config.get("ftp_speed_limit", 0) or 0)
            return int(mbs * 1024) if mbs > 0 else 0
        except Exception:
            return 0

    def _upload_to_ftp(self, key, new_name, media_info, season, new_path, _mark_both, _discard_both, ticket=None,
                       original_name=None):
        """Registra el evento de cancelación individual (ver cancel_file)
        con la clave original y la del nombre nuevo -- la fila de la GUI
        puede tener cualquiera de las dos -- y sube."""
        skip_event = threading.Event()
        keys = {canon_path(key), canon_path(new_path)}
        with self._skip_lock:
            for k in keys:
                self._skip_events[k] = skip_event
        try:
            return self._upload_to_ftp_impl(key, new_name, media_info, season, new_path,
                                            _mark_both, _discard_both, ticket,
                                            original_name=original_name, skip_event=skip_event)
        finally:
            with self._skip_lock:
                for k in keys:
                    if self._skip_events.get(k) is skip_event:
                        del self._skip_events[k]
                for k in [k for k, ev in self._claimed_requests.items() if ev is skip_event]:
                    del self._claimed_requests[k]

    def _claim_request(self, pending: dict, skip_event) -> bool:
        """Reserva la sustitución *pending* para esta subida. False si otra
        subida en curso ya la tiene: esta se trata como una llegada normal
        (el chequeo de duplicados decide), nunca como sustitución."""
        from core.slim_pending import _entry_key
        key = _entry_key(pending)
        with self._skip_lock:
            owner = self._claimed_requests.get(key)
            if owner is not None and owner is not skip_event:
                return False
            self._claimed_requests[key] = skip_event
            return True

    def _upload_to_ftp_impl(self, key, new_name, media_info, season, new_path, _mark_both, _discard_both,
                            ticket=None, original_name=None, skip_event=None):
        if skip_event is None:
            skip_event = threading.Event()
        # original_name: nombre real del archivo al detectarlo (con su
        # caja), para los casos que lo necesitan tal cual (subir con
        # nombre original si rename_remote=False, marcas de contenido).
        # key va en minúsculas en Windows (ver core/path_key.py) y no
        # vale para mostrar ni para nombrar en remoto.
        if not original_name:
            try:
                original_name = Path(new_path).name
            except Exception:
                original_name = ""
        """Construye la ruta remota y sube el archivo ya renombrado.
        Los pasos previos (comprobar/abrir conexión, resolver categoría,
        listar duplicados, espacio libre) van bajo self._ftp_lock: usan
        self.ftp, la única conexión de control compartida entre hilos, y FTP
        es un protocolo secuencial sobre un socket — usarlo desde varios
        hilos a la vez desincroniza peticiones/respuestas (se ven errores
        como "200 NOOP ok" o "331 Please specify the password" tratados como
        fallo) aunque el archivo acabe subiendo en un reintento posterior.
        La transferencia real, en cambio, usa una conexión FTP PROPIA por
        hilo (ver más abajo) en vez de self.ftp, para que varios archivos
        puedan subir de verdad en paralelo cuando "Subidas simultáneas" > 1."""
        host = self.config.get("ftp_host", "")
        if not host:
            _log.info("FTP no configurado, archivo guardado como: %s", new_name)
            self.on_event("skip", f"FTP no configurado — guardado como: {new_name}")
            self.on_file_event(new_path, "skip", new_name=new_name,
                                reason="FTP no configurado — el archivo se renombró pero no se subió")
            _mark_both("sin_ftp", new_name=new_name)
            self.upload_slots.release_ticket_unused(ticket)
            return

        with self._ftp_lock:
            # is_alive: por SFTP is_connected() no pregunta al servidor, y
            # tras horas parada la conexión compartida puede estar muerta
            # sin saberlo (ver SFTPClient.is_alive).
            if not (self.ftp.is_connected() and self.ftp.is_alive()):
                _log.info("Conectando FTP a %s...", host)
                ok2, msg2 = self.ftp.connect(
                    host,
                    int(self.config.get("ftp_port", 21)),
                    self.config.get("ftp_user", ""),
                    self.config.get("ftp_password", ""),
                    bool(self.config.get("ftp_use_tls", False)),
                )
                if not ok2:
                    _log.error("FTP conexion fallida: %s", msg2)
                    self.on_event("error", f"FTP no disponible: {msg2}")
                    self.on_file_event(new_path, "error", new_name=new_name, reason=f"FTP no disponible: {msg2}")
                    _mark_both("error_ftp", new_name=new_name)
                    self.upload_slots.release_ticket_unused(ticket)
                    return
                _log.info("FTP conectado OK")

            cats = self.config.get("ftp_categories", {"tv": [], "movie": [], "libro": []})
            type_cats = cats.get(media_info.media_type, [])
            # La organización real del servidor prevalece sobre la
            # clasificación automática por género -- ver
            # _find_category_with_existing_folder. Caso real que motivó
            # esto: una serie de animación para adultos, ya archivada a
            # mano fuera de la categoría infantil (mismo género,
            # "Animación", que sí coincide con esa categoría), se subió a
            # una carpeta NUEVA en la categoría infantil en vez de a la
            # que ya tenía, porque antes esta función se saltaba
            # directamente a choose_category (solo género) sin comprobar
            # si la serie ya existía en OTRA categoría.
            # El nombre ORIGINAL (no la clave canónica ni new_path): si el
            # archivo ya se renombró, el nombre limpio ya no conserva las
            # marcas que delatan el contenido adulto.
            category, _existing_folder = self._find_category_with_existing_folder(
                type_cats, media_info.title, original_name=original_name)
            if category is None:
                category = choose_category(media_info.genre_ids, type_cats)
            if category is None:
                _log.error("Sin categoría FTP configurada para: %s (%s)", new_name, media_info.media_type)
                self.on_event("error", f"Sin categoría FTP configurada: {new_name}")
                self.on_file_event(new_path, "error", new_name=new_name,
                                    reason="Sin categoría FTP configurada para este tipo de contenido")
                _mark_both("sin_categoria", new_name=new_name)
                self.upload_slots.release_ticket_unused(ticket)
                return
            root = category.get("root", "")
            if not root:
                _log.error("Categoría '%s' sin ruta configurada: %s", category.get("name"), new_name)
                self.on_event("error", f"Categoría '{category.get('name')}' sin ruta configurada: {new_name}")
                self.on_file_event(new_path, "error", new_name=new_name,
                                    reason=f"Categoría '{category.get('name')}' sin ruta configurada")
                _mark_both("sin_ruta", new_name=new_name)
                self.upload_slots.release_ticket_unused(ticket)
                return

            if media_info.media_type == "tv":
                serie_name = self._resolve_series_folder(category, media_info)
            else:
                serie_name = media_info.title

            full_tpl = root.rstrip("/") + "/" + category.get("template", "{serie}/")
            remote_path = self.ftp.build_remote_path(
                full_tpl,
                serie=serie_name,
                season=season,
                year=str(media_info.year or ""),
                media_type=media_info.media_type,
            )

            # "Renombrar archivos en destino" (Ajustes) — si está desactivado,
            # se sube con el nombre ORIGINAL (el que tenía al detectarlo,
            # antes de cualquier renombrado local), aunque la carpeta se siga
            # organizando por serie/temporada según TMDB.
            remote_filename = new_name if self.config.get("rename_remote", True) else original_name

            # Reemplazo por adelgazamiento (ver core/slim_pending.py): si
            # esta llegada es la versión ligera de un gordo pendiente
            # (⬇ de Liberar espacio), el gordo se borra DESPUÉS de subir
            # la ligera con éxito verificado, nunca antes. Solo se
            # empareja con la ligera ya completa en local y pesando <=
            # 85% del gordo (lo garantiza find_match); si la subida
            # falla, el gordo sigue intacto y el pendiente se conserva
            # para reintentar. El chequeo de duplicados de abajo deja
            # pasar la ligera aunque el gordo aún esté (solo si es ÉL).
            _slimpend = None
            _reqpend = None           # sustitución pedida desde la web (ver abajo)
            _req_old = ""             # archivo viejo que sustituye (el duplicado hallado)
            _heavy_remote_size = -1   # medido antes de subir; -1 = sin medir (ver evento "slim_replaced")
            _slim_heavy_gone = False  # el gordo ya no estaba al medir (ver rama de reemplazo)
            try:
                from core.slim_pending import (load_pending, find_match, is_request,
                                               consume as _consume_pending)
                try:
                    _slim_local_size = Path(new_path).stat().st_size
                except OSError:
                    _slim_local_size = 0
                _slimpend = find_match(
                    load_pending(), media_info.media_type, media_info.title,
                    getattr(media_info, "season", None), getattr(media_info, "episode", None),
                    str(media_info.year or ""), _slim_local_size,
                    tmdb_id=getattr(media_info, "tmdb_id", None))
                if _slimpend is not None and is_request(_slimpend):
                    # Sustitución pedida desde la web (flag "replace", ver
                    # core/download_requests.py): no hay gordo conocido ni
                    # tope de tamaño; el viejo es el duplicado que se
                    # encuentre más abajo y se borra tras subir, igual
                    # que en el adelgazamiento.
                    _reqpend, _slimpend = _slimpend, None
                    if not self._claim_request(_reqpend, skip_event):
                        _log.info("Sustitución ya en curso con otro archivo, %s se trata "
                                  "como llegada normal", new_name)
                        _reqpend = None
            except Exception:
                _slimpend = _reqpend = None
            if _reqpend is not None:
                _log.info("Sustitución pedida desde la web: %s se sube aunque ya exista", new_name)
                self.on_event("info", f"Sustitución pedida: subiendo {new_name} "
                                      "(el viejo se borra después)")
            if _slimpend is not None:
                _heavy = _slimpend.get("heavy_remote_file", "")
                try:
                    _heavy_remote_size = self.ftp.get_remote_size(_heavy) if _heavy else None
                except Exception:
                    _heavy_remote_size = -1
                _slim_heavy_gone = _heavy_remote_size is None
                if _slim_heavy_gone:
                    # El gordo ya no está (borrado a mano entre medias):
                    # consumir el pendiente y subir con normalidad.
                    _log.info("Reemplazo: el gordo ya no está en el servidor, se sube la ligera: %s", new_name)
                    self.on_event("info", f"El gordo ya no estaba, se sube la ligera: {new_name}")
                    try:
                        _consume_pending(_slimpend)
                    except Exception:
                        pass
                else:
                    # El gordo se borra DESPUÉS de subir la ligera con
                    # éxito verificado, nunca antes: borrar primero
                    # dejaba al servidor sin ninguna de las dos versiones
                    # si la subida fallaba a medias (visto con temporadas
                    # enteras adelgazadas de golpe). El chequeo de
                    # duplicados de más abajo deja pasar la ligera aunque
                    # el gordo aún esté (ver _slim_heavy_basename).
                    _log.info("Reemplazo: %s es la ligera de %s (%s), se sube primero",
                              new_name, _heavy, _heavy_remote_size)
                    self.on_event("info", f"Reemplazo: subiendo ligera {new_name} "
                                          "(el gordo se borra después)")
                    # renamed_on_disk: con "Renombrar en origen" desactivado
                    # el archivo conserva su nombre; sin esto la fila pasaba
                    # a apuntar a <carpeta>/<new_name>, que no existe, y los
                    # eventos siguientes ya no la encontraban (se quedaba
                    # en "Renombrado" para siempre: real, DC Liga de
                    # supermascotas).
                    self.on_file_event(new_path, "renamed", new_name=new_name,
                                        reason=f"Reemplazo de versión pesada ({_heavy})",
                                        is_slim=True,
                                        renamed_on_disk=Path(new_path).name == new_name)

            # "Ya existe en el servidor": si en la carpeta remota de destino
            # ya hay un archivo con EXACTAMENTE este mismo nombre y ya está
            # completo, no se sube. find_duplicate (justo debajo) excluye a
            # propósito el nombre exacto (others = [f for f in existing if
            # f != current_filename]) porque asume que un archivo ya subido
            # con ese nombre ES el propio -- pero eso falla cuando el mismo
            # contenido se descarga dos veces (p.ej. la misma película con
            # otra fuente): el nombre limpio coincide y un STOR posterior
            # sobrescribía en silencio la copia ya subida. Visto de verdad:
            # "La Odisea (2026)" descargada dos veces, la 2ª subida machacó
            # la 1ª. En modo automático no hay diálogo de "sobrescribir"
            # como en la subida manual: se omite. Un parcial más pequeño no
            # cuenta como "ya existe": se sube de nuevo para completarse.
            remote_file_full = f"{remote_path.rstrip('/')}/{remote_filename}"
            # Adelgazar con el MISMO nombre que el gordo (lo normal: los dos
            # salen de la misma plantilla): el "ya existe" de abajo es el
            # propio gordo y omitía la ligera como duplicado (real: DC Liga
            # de supermascotas, 2,1 GB contra 12,7 GB). Se sube a un nombre
            # temporal oculto y, ya verificada, se borra el gordo y se
            # renombra a su sitio: si la subida falla, el gordo sigue.
            _slim_same_name = False
            if _slimpend is not None and not _slim_heavy_gone:
                try:
                    _heavy_full = (_slimpend.get("heavy_remote_file", "") or "").replace("\\", "/")
                except Exception:
                    _heavy_full = ""
                import posixpath as _pp
                _slim_same_name = bool(_heavy_full) and (
                    _pp.normpath(_heavy_full) == _pp.normpath(remote_file_full))
            # Nombre fijo (sin pid): un intento cortado se pisa en el
            # siguiente en vez de dejar temporales huérfanos.
            upload_filename = (f".{remote_filename}.ligera.tmp"
                               if _slim_same_name else remote_filename)
            remote_size = (None if _slim_same_name
                           else self.ftp.get_remote_size(remote_file_full))
            try:
                local_size = Path(new_path).stat().st_size
            except OSError:
                local_size = 0
            _overwrite_dirty = False
            if remote_size is not None and _reqpend is not None:
                # Mismo nombre: el STOR lo sobrescribe (sin reanudar, ver
                # upload_file try_resume=False), no hay viejo que borrar.
                _log.info("Sustitución: %s se sobrescribe en el servidor", remote_filename)
            elif (remote_size is not None and remote_size > local_size
                    and self.ftp._local_is_prefix_of_remote(remote_file_full, Path(new_path), remote_size)):
                # Es ESTE archivo con bytes de más al final (dos subidas a
                # la vez a la misma ruta, o un "el servidor tiene más bytes
                # de los esperados" anterior): antes el reintento lo daba
                # por "ya existe" y se quedaba roto. Se sobrescribe entero.
                _log.warning("El servidor tiene %s con %s bytes de más, se vuelve a subir limpio",
                             remote_filename, remote_size - local_size)
                self.on_event("info", f"En el servidor estaba con bytes de más, se resube: {new_name}")
                _overwrite_dirty = True
            elif remote_size is not None and (
                    remote_size >= local_size
                    or not self.ftp._is_prefix_of_local(remote_file_full, Path(new_path), remote_size)):
                # Más pequeño solo cuenta como parcial si ES el principio de
                # este archivo. Si no, es otra versión ya completa con el
                # mismo nombre, y antes se machacaba en silencio (real:
                # "Dragon Ball Daima 1x07 Collar.mkv", 277 MB sustituido por
                # otro de 1,4 GB el 5/10 sin ningún aviso).
                _log.info("Ya existe en el servidor, se omite: %s (ya existe %s)", new_name, remote_filename)
                self.on_event("skip", f"Ya existe en el servidor ({remote_filename}): {new_name}")
                self.on_file_event(new_path, "skip", new_name=new_name,
                                    reason=f"Ya existe en el servidor: {remote_filename}")
                _mark_both("duplicado", new_name=new_name)
                self.upload_slots.release_ticket_unused(ticket)
                return

            # Detección de duplicados: ¿ya hay en esa carpeta remota un
            # archivo DISTINTO que representa el mismo contenido (mismo
            # episodio, u otra versión de la misma película)? En modo
            # automático, sin nadie mirando un diálogo, se omite
            # directamente en vez de preguntar -- más seguro que subir
            # (o sobrescribir) sin supervisión.
            from core.duplicate_detect import find_duplicate
            existing_files = self.ftp.list_files_checked(remote_path)
            if existing_files is None:
                # Listado fallido (timeout, conexión caída): antes era []
                # y pasaba como "sin duplicados", subiendo encima de lo que
                # ya hubiera. Sin saber qué hay, no se sube; error_ftp se
                # reintenta en el siguiente ciclo (ver _MAX_RETRY_ATTEMPTS).
                _log.warning("No se pudo listar %s para buscar duplicados, se reintentará: %s",
                             remote_path, new_name)
                self.on_file_event(new_path, "error", new_name=new_name,
                                   reason="No se pudo listar la carpeta del servidor para "
                                          "comprobar duplicados")
                _mark_both("error_ftp", new_name=new_name)
                self.upload_slots.release_ticket_unused(ticket)
                return
            dup = find_duplicate(existing_files, media_info, remote_filename)
            if dup and _slimpend is not None and not _slim_heavy_gone:
                # El "duplicado" puede ser el propio gordo a reemplazar,
                # que sigue ahí a propósito hasta que la ligera esté
                # subida (ver arriba): solo se deja pasar si es ÉL (mismo
                # nombre que el pendiente), no otro archivo cualquiera.
                try:
                    _heavy_base = Path(_slimpend.get("heavy_remote_file", "") or "").name
                except Exception:
                    _heavy_base = ""
                if _heavy_base and dup == _heavy_base:
                    _log.info("Reemplazo: el duplicado es el gordo pendiente (%s), se continúa", dup)
                    dup = None
            if dup and _reqpend is not None:
                _req_old = dup
                _log.info("Sustitución: el duplicado %s se borrará tras subir %s", dup, new_name)
                dup = None
            if dup:
                _log.info("Duplicado detectado, se omite: %s (ya existe %s)", new_name, dup)
                self.on_event("skip", f"Duplicado (ya existe {dup}): {new_name}")
                self.on_file_event(new_path, "skip", new_name=new_name,
                                    reason=f"Ya existe otro archivo para este mismo contenido: {dup}")
                _mark_both("duplicado", new_name=new_name)
                self.upload_slots.release_ticket_unused(ticket)
                return

            # Comprobación de espacio libre en el disco concreto de destino
            # (no del servidor en general -- el mismo servidor puede tener
            # varias rutas en discos distintos) antes de empezar a subir
            # nada. Si el servidor no soporta ningún comando de espacio
            # libre (p.ej. vsftpd, el nuestro), get_free_space() devuelve
            # None y este chequeo simplemente no aplica -- igual que en la
            # subida manual.
            try:
                local_size = Path(new_path).stat().st_size
            except OSError:
                local_size = 0
            free = self.ftp.get_free_space(remote_path)
            if free is None and self.config.get("jellyfin_enabled"):
                # Igual que en la subida manual: si el FTP no da el dato,
                # usar el de Jellyfin (>= 10.11) si está configurado,
                # emparejando por la raíz de la categoría.
                from core.media_server_refresh import get_jellyfin_free_space_for_root
                free = get_jellyfin_free_space_for_root(
                    root, self.config.get("jellyfin_host", ""),
                    self.config.get("jellyfin_api_key", ""))
            if free is not None and free < local_size:
                _log.error("Sin espacio en el disco de destino para %s (libre: %s, necesita: %s)",
                           new_name, free, local_size)
                self.on_event("error", f"Disco lleno en el servidor: {new_name}")
                self.on_file_event(new_path, "error", new_name=new_name,
                                    reason=f"Disco lleno en el servidor (libre: {free/(1024**3):.1f} GB)")
                _mark_both("disco_lleno", new_name=new_name)
                self.upload_slots.release_ticket_unused(ticket)
                return

            # "en cola": TODAVÍA no hay turno de "Subidas simultáneas"
            # garantizado -- si varios archivos nuevos se detectan a la vez,
            # cada uno llega hasta aquí en su propio hilo (esta parte, bajo
            # self._ftp_lock, es rápida) y todos pasarían este punto casi a
            # la vez. Marcarlos "subiendo" ya aquí hacía que 5 archivos
            # detectados juntos se vieran los 5 "Subiendo" aunque solo uno
            # pudiera transferir de verdad a la vez -- el evento "uploading"
            # de verdad se dispara más abajo, solo tras conseguir turno.
            _log.info("En cola: %s → %s/%s", new_name, remote_path, remote_filename)
            self.on_file_event(new_path, "queued", new_name=new_name,
                               is_slim=(_slimpend is not None))

        # A PROPÓSITO fuera de self._ftp_lock: "Subidas simultáneas" es un
        # cupo GLOBAL compartido con la subida manual (ver
        # core/upload_slots.py) -- si está ocupado por una subida manual
        # puede tardar minutos en liberarse, y mientras se espera no hay
        # ningún uso real de self.ftp en curso. Esperar aquí DENTRO del
        # candado (como estaba antes) monopolizaba la conexión compartida
        # todo ese tiempo, dejando sin responder cualquier otra parte de la
        # app que también la necesita (refresco de espacio libre, "Probar
        # conexión"...) aunque no hubiera ninguna transferencia en marcha --
        # visto de verdad: el indicador de espacio se quedaba sin
        # actualizarse mientras el automático llevaba un rato en marcha.
        # Estrangulado (ver _upload_tick_due): sin esto cada bloque
        # disparaba un evento y el hilo principal se pasaba la subida
        # entera digiriendo progreso obsoleto en vez de pintar.
        _tick_state = {"pct": None, "ts": 0.0}

        def _progress_cb(sent, total, speed):
            pct = sent / total if total > 0 else 0.0
            now = time.time()
            if not _upload_tick_due(_tick_state["pct"], _tick_state["ts"], pct, now):
                return
            _tick_state["pct"], _tick_state["ts"] = pct, now
            # El worker de solicitudes enseña este % en la web cuando lo
            # subido es algo pedido (mismo tmdb/temporada/episodio).
            try:
                _report_upload_progress(
                    getattr(media_info, "media_type", ""),
                    getattr(media_info, "tmdb_id", 0),
                    getattr(media_info, "season", None),
                    getattr(media_info, "episode", None), pct)
            except Exception:
                pass
            self.on_file_event(new_path, "uploading", new_name=new_name, progress=pct, speed=speed,
                               is_slim=(_slimpend is not None))

        if not self.upload_slots.acquire(cancel_event=_AnyEvent(self._stop, skip_event), ticket=ticket):
            _log.info("Subida cancelada esperando turno: %s", new_name)
            if skip_event.is_set() and not self._stop.is_set():
                self._on_upload_skipped(new_path, new_name, _mark_both)
                return
            self.on_event("info", "Subida cancelada por parada del modo automático")
            self.on_file_event(new_path, "skip", new_name=new_name,
                                reason="Subida cancelada al detener el modo automático")
            _discard_both()
            return
        _log.info("Subiendo: %s → %s/%s", new_name, remote_path, remote_filename)
        self.on_event("info", f"Subiendo: {new_name}")
        self.on_file_event(new_path, "uploading", new_name=new_name, progress=0.0, speed=0.0,
                           is_slim=(_slimpend is not None))
        try:
            # Conexión PROPIA para la transferencia real, NO self.ftp: ese es
            # el canal de control compartido (correcto para las operaciones
            # rápidas de arriba, bajo self._ftp_lock), pero reutilizarlo
            # también aquí serializaba TODAS las subidas detrás de ese mismo
            # candado -- upload_slots ya podía conceder varios turnos a la
            # vez, pero todos esperaban el mismo socket para transferir de
            # verdad (varios archivos en "Subiendo" a la vez, solo uno
            # avanzando). upload_slots.acquire() ya limita cuántas
            # conexiones de este tipo se abren a la vez (mismo cupo que la
            # subida manual), así que abrir una por transferencia es seguro.
            own_ftp = self._ftp_factory()
            ok_conn, msg_conn = own_ftp.connect(
                host,
                int(self.config.get("ftp_port", 21)),
                self.config.get("ftp_user", ""),
                self.config.get("ftp_password", ""),
                bool(self.config.get("ftp_use_tls", False)),
            )
            if not ok_conn:
                _log.error("FTP conexion fallida (subida): %s", msg_conn)
                ok3, msg3 = False, msg_conn
            else:
                _remote_full_up = f"{remote_path.rstrip('/')}/{upload_filename}"
                with self._skip_lock:
                    self._uploading_remote.add(_remote_full_up)
                try:
                    ok3, msg3 = own_ftp.upload_file(
                        new_path, remote_path,
                        progress_cb=_progress_cb,
                        cancel_event=self._stop,
                        skip_event=skip_event,
                        speed_limit_kbs=self._get_speed_limit_kbs,
                        remote_filename=upload_filename,
                        # Reanudar el parcial si lo es de verdad (ver
                        # _is_prefix_of_local): tras un reinicio a media
                        # subida se continúa, no se reenvía desde cero.
                        # Salvo sustitución pedida o remoto con bytes de
                        # más: ahí se sobrescribe.
                        try_resume=(_reqpend is None and not _overwrite_dirty
                                    and not _slim_same_name),
                    )
                finally:
                    with self._skip_lock:
                        self._uploading_remote.discard(_remote_full_up)
                    own_ftp.disconnect()
        finally:
            self.upload_slots.release()
            # La subida terminó (ok, cancelada, saltada o error): el %
            # ya no vale para nadie.
            try:
                _discard_upload_progress(
                    getattr(media_info, "media_type", ""),
                    getattr(media_info, "tmdb_id", 0),
                    getattr(media_info, "season", None),
                    getattr(media_info, "episode", None))
            except Exception:
                pass
        if ok3:
            _log.info("FTP upload OK: %s -> %s", new_name, remote_path)
            self.on_event("ok", f"✓ Subido: {new_name}")
            # remote_full: la ruta REAL en el servidor. Sin esto la GUI
            # guardaba en el historial la ruta local en el campo "remote"
            # (ver gui/app.py, evento "uploaded"), así que de 500 registros
            # 241 no sabían dónde había quedado el archivo -- justo el dato
            # que hace falta para poder ofrecer "borrar también del servidor".
            self.on_file_event(new_path, "uploaded", new_name=new_name, size=local_size,
                                 remote_full=f"{remote_path.rstrip('/')}/{remote_filename}",
                                 is_slim=(_slimpend is not None))
            _mark_both("subido", new_name=new_name)
            if _slimpend is not None and not _slim_heavy_gone:
                # Borrar el gordo AHORA que la ligera está confirmada en
                # el servidor (nunca antes: ver el match de más arriba).
                # Comando rápido en la conexión compartida, como el resto
                # de operaciones de control (ver with self._ftp_lock).
                _heavy = _slimpend.get("heavy_remote_file", "")
                _ok_del, _msg_del = (False, "sin ruta del gordo")
                _gone = False
                try:
                    with self._ftp_lock:
                        try:
                            if _heavy:
                                _ok_del, _msg_del = self.ftp.delete_file(_heavy)
                        except Exception as e:
                            _ok_del, _msg_del = False, str(e)
                        try:
                            _gone = self.ftp.get_remote_size(_heavy) is None if _heavy else False
                        except Exception:
                            _gone = False
                except Exception as e:
                    _ok_del, _msg_del, _gone = False, str(e), False
                _tmp_full = f"{remote_path.rstrip('/')}/{upload_filename}"
                if _slim_same_name and _ok_del and _gone:
                    # La ligera está con nombre temporal: a su sitio.
                    try:
                        with self._ftp_lock:
                            _ok_mv, _msg_mv = self.ftp.rename_file(_tmp_full, remote_file_full)
                    except Exception as e:
                        _ok_mv, _msg_mv = False, str(e)
                    if not _ok_mv:
                        _log.error("Gordo borrado pero no se pudo renombrar la ligera %s -> %s (%s): "
                                   "renómbrala a mano", _tmp_full, remote_file_full, _msg_mv)
                        self.on_event("error", f"Ligera subida como {upload_filename}: no se pudo "
                                               f"renombrar a {remote_filename} ({_msg_mv}), hazlo a mano")
                elif _slim_same_name:
                    # El gordo no se pudo borrar: la ligera temporal sobra.
                    try:
                        with self._ftp_lock:
                            self.ftp.delete_file(_tmp_full)
                    except Exception:
                        pass
                if _ok_del and _gone:
                    try:
                        _consume_pending(_slimpend)
                    except Exception:
                        pass
                    _log.info("Sustituido: ligera subida, borrado gordo %s (%s)",
                              _heavy, _heavy_remote_size)
                    self.on_event("info", f"Sustituido: borrado el gordo, ligera en servidor: {new_name}")
                else:
                    # La ligera YA está subida (no se pierde nada), pero el
                    # gordo sigue ahí: se consume el pendiente para no dejar
                    # un estado a medias que nunca se reintentaría (la
                    # ligera local se elimina tras el OK igual que siempre)
                    # y se avisa para borrarlo a mano; Liberar espacio lo
                    # seguirá listando como gordo.
                    _log.warning("Ligera subida pero no se pudo borrar el gordo %s (%s): bórralo a mano",
                                 _heavy, _msg_del)
                    self.on_event("error", f"Ligera subida, pero no se pudo borrar el gordo ({_heavy}): {_msg_del}")
                    try:
                        _consume_pending(_slimpend)
                    except Exception:
                        pass
                    _slimpend = None
            if _reqpend is not None:
                self._finish_request_replacement(_reqpend, remote_path, remote_filename,
                                                 _req_old, new_name)
            if _slimpend is not None:
                # Esta subida era un reemplazo por adelgazamiento (gordo
                # borrado tras confirmar la ligera —o ya no estaba—):
                # avisar a la GUI para que refresque esa serie en Liberar
                # espacio sin repetir el análisis completo y sume el
                # ahorro al ranking de adelgazadores (ver
                # core/app_files_core.py::_on_auto_file_event "slim_replaced").
                try:
                    _heavy_size = _heavy_remote_size
                    if not isinstance(_heavy_size, int) or _heavy_size < 0:
                        try:
                            _heavy_size = int(_slimpend.get("heavy_size") or 0)
                        except (TypeError, ValueError):
                            _heavy_size = 0
                    try:
                        _light_size = int(local_size or 0)
                    except (TypeError, ValueError):
                        _light_size = 0
                    self.on_file_event(new_path, "slim_replaced", new_name=new_name,
                                       heavy_remote_file=_slimpend.get("heavy_remote_file", ""),
                                       remote_full=remote_file_full, size=_light_size,
                                       added_by=_slimpend.get("added_by", "") or "",
                                       saved_bytes=max(0, _heavy_size - _light_size))
                except Exception:
                    pass
            from core.media_server_refresh import trigger_refresh
            trigger_refresh(self.config, media_info=media_info)
            # Acción post-proceso: solo tras subida exitosa
            self._apply_post_process_action(Path(new_path))
        elif msg3 == "cancelado":
            _log.info("Subida cancelada: %s", new_name)
            self.on_event("info", "Subida cancelada por parada del modo automático")
            self.on_file_event(new_path, "skip", new_name=new_name,
                                reason="Subida cancelada al detener el modo automático")
            _discard_both()
        elif msg3 == "saltado":
            # Cancelada a mano (ver cancel_file): el parcial no debe
            # quedarse en el servidor, donde el servidor multimedia lo
            # indexaría como si fuera el archivo completo.
            # upload_filename: en un adelgazamiento con el mismo nombre el
            # parcial es el temporal -- el nombre final es el GORDO.
            remote_full = f"{remote_path.rstrip('/')}/{upload_filename}"
            try:
                with self._ftp_lock:
                    self.ftp.delete_file(remote_full)
            except Exception:
                _log.warning("No se pudo borrar el parcial %s", remote_full, exc_info=True)
            self._on_upload_skipped(new_path, new_name, _mark_both)
        else:
            _log.error("FTP upload fallido: %s | %s", new_name, msg3)
            if _slim_same_name:
                # Temporal a medias: fuera (el gordo no se ha tocado).
                try:
                    with self._ftp_lock:
                        self.ftp.delete_file(f"{remote_path.rstrip('/')}/{upload_filename}")
                except Exception:
                    pass
            self.on_event("error", f"Error FTP al subir {new_name}: {msg3}")
            self.on_file_event(new_path, "error", new_name=new_name, reason=f"Error FTP al subir: {msg3}")
            _mark_both("error_ftp", new_name=new_name)

    def _on_upload_skipped(self, new_path, new_name, _mark_both):
        """Subida cancelada a mano: "descartado" es estado protegido, así
        que el siguiente escaneo no vuelve a cogerlo (lo mismo que escribe
        la GUI al quitarlo de la lista, ver mark_discarded)."""
        _log.info("Subida cancelada a mano: %s", new_name)
        self.on_event("info", f"Subida cancelada: {new_name}")
        self.on_file_event(new_path, "skip", new_name=new_name,
                           reason="Subida cancelada a mano")
        _mark_both("descartado", new_name=new_name)

    def _finish_request_replacement(self, pending: dict, remote_path: str,
                                    remote_filename: str, old_name: str, new_name: str):
        """Tras subir con éxito una sustitución pedida desde la web (ver
        core/slim_pending.py, "kind": "request"): borra el archivo viejo
        (*old_name*, en la misma carpeta) si era otro nombre y consume el
        pendiente. Si el borrado falla, lo nuevo YA está subido: se avisa
        para borrar el viejo a mano y se consume igual (sin estado a
        medias que nunca se reintentaría, mismo criterio que el gordo)."""
        from core.slim_pending import consume as _consume_pending
        if old_name and old_name != remote_filename:
            old_full = f"{remote_path.rstrip('/')}/{old_name}"
            ok_del, msg_del = False, ""
            with self._skip_lock:
                in_flight = old_full in self._uploading_remote
            if in_flight:
                # El "viejo" es otra subida de este mismo watcher aún en
                # marcha: borrarlo ahora la deja sin archivo en el servidor
                # aunque luego diga OK. Se deja estar y se avisa.
                _log.warning("Sustitución: %s se está subiendo ahora mismo, no se borra "
                             "(quedan los dos, borra uno a mano)", old_full)
                self.on_event("error", f"Sustitución: {old_name} se está subiendo, no se borra")
                try:
                    _consume_pending(pending)
                except Exception:
                    pass
                return
            try:
                with self._ftp_lock:
                    ok_del, msg_del = self.ftp.delete_file(old_full)
            except Exception as e:
                ok_del, msg_del = False, str(e)
            if ok_del:
                _log.info("Sustituido (petición web): borrado %s, en servidor %s", old_full, new_name)
                self.on_event("info", f"Sustituido: borrado {old_name}, en servidor {new_name}")
            else:
                _log.warning("Sustitución subida pero no se pudo borrar %s (%s): bórralo a mano",
                             old_full, msg_del)
                self.on_event("error", f"Sustitución subida, pero no se pudo borrar {old_name}: {msg_del}")
        else:
            _log.info("Sustituido (petición web): %s", new_name)
            self.on_event("info", f"Sustituido: {new_name}")
        try:
            _consume_pending(pending)
        except Exception:
            pass

    # ── Carpeta de serie en el FTP ─────────────────────────────────────────────

    def _find_category_with_existing_folder(self, categories: list, title: str,
                                             original_name: str = None) -> tuple:
        """Busca en TODAS las *categories* (ya filtradas por tipo de media)
        si el título a subir ya tiene carpeta en alguna de ellas -- para
        que la organización real del servidor prevalezca sobre la
        clasificación automática por género (ver el comentario en
        _process, que llama a esto antes de choose_category). Mismo
        emparejamiento de alta confianza que la GUI (ver
        gui/app.py::_find_category_with_existing_folder), compartido vía
        core.ftp_categories.find_existing_category_folder -- aquí solo
        cambia CÓMO se lista/cachea cada raíz: siempre una conexión ya
        abierta (self.ftp, dentro de self._ftp_lock) y siempre de verdad
        (sin equivalente a use_cache_only -- este método solo se llama una
        vez por archivo procesado, no en un redibujado de la interfaz)."""
        def dir_lookup(root):
            if root not in self._ftp_dir_cache:
                # Dos listados, no uno -- mismo motivo que en
                # gui/app.py::_find_category_with_existing_folder: un único
                # NLST a una raíz grande a veces vuelve incompleto sin dar
                # ningún error, y eso es precisamente el tipo de fallo que
                # este método existe para evitar (una carpeta ya existente
                # que no se detecta, así que se crea una nueva por error).
                first = set(self.ftp.list_dirs(root))
                second = set(self.ftp.list_dirs(root))
                self._ftp_dir_cache[root] = list(first | second)
            return self._ftp_dir_cache[root]

        from core.ftp_categories import find_existing_category_folder
        return find_existing_category_folder(categories, title, None, dir_lookup,
                                              original_name=original_name)

    def _resolve_series_folder(self, category: dict, media_info) -> str:
        """Si ya existe en la raíz de *category* una carpeta con nombre muy
        parecido (idioma, abreviatura...) a la serie a subir, la reutiliza en
        vez de crear una nueva a mayores. Sin interacción posible aquí, solo
        se aplica si la coincidencia es muy alta; si no, se crea carpeta nueva
        como hasta ahora."""
        desired = media_info.title
        key = media_info.tmdb_id
        if key in self._series_folder_cache:
            return self._series_folder_cache[key]

        chosen = desired
        root = category.get("root", "")
        if root:
            if root not in self._ftp_dir_cache:
                self._ftp_dir_cache[root] = self.ftp.list_dirs(root)
            existing = self._ftp_dir_cache[root]
            sanitized_desired = _ftp_safe(desired)
            if sanitized_desired in existing:
                chosen = sanitized_desired
            else:
                # En modo estricto + anotación, igual que la GUI (ver
                # gui/app.py::_resolve_series_folder): el modo laxo da 0.90
                # a cualquier prefijo literal y fusionó "Dragon Ball Daima"
                # con la carpeta "Dragon Ball" (serie distinta), para luego
                # omitir su 1x01 como "duplicado" del 1x01 ajeno. Sin nadie
                # para contestar un diálogo, ante la duda se crea carpeta
                # nueva (dirección segura: subir de más, nunca bloquear de
                # menos); la reutilización legítima ("Desencanto" ->
                # "Desencanto (Disenchantment)", año suelto...) sigue casando
                # en estricto. Ver core/series_match.py.
                candidate, ratio = best_match(desired, existing, min_ratio=0.90,
                                              strict=True, allow_annotation=True)
                if candidate:
                    chosen = candidate
                    _log.info("Carpeta de serie reutilizada (%.0f%% parecido): '%s' -> '%s'",
                              ratio * 100, desired, candidate)

        self._series_folder_cache[key] = chosen
        return chosen

    # ── Persistencia ───────────────────────────────────────────────────────────

    def _mark(self, key: str, status: str, new_name: str = None):
        # Clave canónica (ver core/path_key.py): la GUI escribe las suyas
        # ya canónicas (ver App._db_key) y el escaneo también; por si algún
        # llamador trae otra forma, se unifica aquí (idempotente).
        try:
            key = canon_path(key)
        except Exception:
            pass
        if status not in _PROTECTED_STATUSES:
            # No pisar en disco un estado protegido que la GUI ya haya
            # fijado a mano MIENTRAS este archivo se procesaba por su
            # cuenta -- p.ej. el usuario identifica el TMDB ID a mano justo
            # mientras un hilo de _process() ya en marcha, con su propia
            # detección desactualizada, seguía intentando. _save_db() vuelca
            # TODO self._processed sin fusionar con el disco, así que sin
            # esta comprobación el resultado tardío de ese hilo borraba la
            # marca manual del archivo, y el siguiente escaneo lo volvía a
            # ver como "fallido" y lo reprocesaba con el mismo resultado de
            # siempre, en bucle indefinido (visto de verdad: "Confianza
            # insuficiente" repitiéndose cada ciclo tras asignar el TMDB a
            # mano).
            current_status = self._load_db().get(key, {}).get("status", "")
            if current_status in _PROTECTED_STATUSES:
                _log.info("_mark: se descarta '%s' para %s -- ya protegido en disco como '%s'",
                          status, Path(key).name, current_status)
                self._in_progress.discard(key)
                return
        _log.debug("_mark: %s → %s", Path(key).name, status)
        entry = {
            "status":   status,
            "new_name": new_name,
            "ts":       time.time(),
        }
        # Arrastra la cuenta de reintentos que dejó _should_process al borrar
        # la entrada anterior -- solo para los estados de fallo, que son los
        # únicos que se reintentan (ver _MAX_RETRY_ATTEMPTS).
        attempts = self._pending_attempts.pop(key, 0)
        if status not in _PROTECTED_STATUSES and attempts:
            entry["attempts"] = attempts
        self._processed[key] = entry
        self._in_progress.discard(key)
        self._save_entry(key, entry)

    def _load_db(self) -> dict:
        try:
            p = _processed_db_path()
            if not p.exists():
                return {}
            raw = json.loads(p.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return {}
            # Migrar claves a canónicas (ver core/path_key.py): la base de
            # sesiones anteriores guarda la caja que trajera cada ruta y
            # sin esto esas marcas no casarían nunca más (el watcher
            # reprocesaría como nuevos archivos ya subidos). En colisión
            # (mismo archivo dos veces) gana la marca más reciente.
            merged = {}
            for k, v in raw.items():
                try:
                    ck = canon_path(k)
                except Exception:
                    ck = k
                prev = merged.get(ck)
                if prev is None:
                    merged[ck] = v
                    continue
                try:
                    ts_new = float((v or {}).get("ts", 0) or 0)
                    ts_old = float((prev or {}).get("ts", 0) or 0)
                except (TypeError, ValueError):
                    ts_new, ts_old = 0, 0
                if ts_new >= ts_old:
                    merged[ck] = v
            return merged
        except Exception:
            pass
        return {}

    def _save_entry(self, key: str, entry: dict):
        """Fusión leer-modificar-escribir con lo que haya AHORA MISMO en
        disco -- no basta con volcar self._processed entero (lo que hacía
        antes _save_db()): mientras este hilo esperaba la estabilidad del
        archivo o la respuesta de TMDB (varios segundos), la GUI puede
        haber marcado a mano OTRO archivo distinto (identificado/subido
        manualmente) directamente en el JSON. Un volcado ciego de
        self._processed -- desactualizado desde el último _scan(), que es
        el único momento en que se sincroniza con disco -- borraba esa
        marca reciente sin querer. Visto de verdad: archivos ya subidos a
        mano volvían a aparecer como "nuevos" para AutoWatcher tras
        reiniciar la app, porque el _save_db() de OTRO archivo procesado
        casi a la vez pisaba el "subido" que la GUI acababa de escribir."""
        try:
            key = canon_path(key)
        except Exception:
            pass
        try:
            with _DB_LOCK:
                db = self._load_db()
                db[key] = entry
                write_json_atomic(_processed_db_path(), db)
        except Exception:
            pass

    def _delete_entry(self, key: str):
        """Mismo motivo que _save_entry -- fusión con disco en vez de
        volcar self._processed entero."""
        try:
            key = canon_path(key)
        except Exception:
            pass
        try:
            with _DB_LOCK:
                db = self._load_db()
                if key in db:
                    del db[key]
                    write_json_atomic(_processed_db_path(), db)
        except Exception:
            pass
