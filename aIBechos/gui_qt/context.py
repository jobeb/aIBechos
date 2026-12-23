"""
Estado y servicios compartidos por todas las pestañas de la interfaz Qt:
configuración, cliente TMDB, favoritos/reservas (con su sincronización por
FTP), aviso en la barra de estado, enlaces personalizables...

Es el equivalente a los métodos "de servicio" que en la versión Tk viven
repartidos por la clase App (_toggle_favorite, _push_reservations_to_ftp,
_open_custom_link...). Nada de aquí crea widgets salvo los avisos modales
(QMessageBox) que necesitan un padre.
"""

from __future__ import annotations

import json
import threading
import time
import webbrowser

import requests
from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QMessageBox

from config import Config
from core import shared_data
from core.amule_download import EC_LOCK
from core.api_client import TMDBClient
from core.applog import get_logger
from core.transfer import make_client
from gui_qt.bridge import ui, run_in_thread
from gui_qt.theme import ERROR_COLOR, PENDING_COLOR, SUCCESS_COLOR, WARNING_COLOR

_log = get_logger("aIBechos.qt", "app.log")


class AppContext(QObject):
    status = Signal(str, str)            # texto, color
    favorites_changed = Signal()
    reservations_changed = Signal()
    missing_cache_changed = Signal()     # missing_episodes_cache.json cambió en disco

    _SYNC_MIN_INTERVAL = 20   # s, mismo freno que la versión Tk

    def __init__(self, config: Config | None = None):
        super().__init__()
        self.config = config or Config()
        self.tmdb = TMDBClient(self.config.get("tmdb_api_key", ""))
        from core.favorites import load_local_cache as _load_fav
        from core.reservations import load_local_cache as _load_res
        self.favorites = _load_fav()
        self.reservations = _load_res()
        self.ec_lock = EC_LOCK
        # Prioridad de la búsqueda manual de aMule sobre las automáticas: las
        # de fondo (autocompletado, solicitudes...) ceden el paso para no
        # borrar en aMule los resultados que el usuario acaba de buscar y va a
        # descargar (ver core/ec_priority.py y core/amule_download.auto_download).
        from core.ec_priority import ManualSearchPriority
        self.manual_search_priority = ManualSearchPriority()
        self._last_sync = {}
        self._ftp_dir_cache = {}       # raíz FTP -> carpetas, vive lo que dure la sesión
        self._ftp_dir_lock = threading.Lock()
        # Cortafuegos anti-baneo: si un connect falla por usuario/contraseña
        # incorrectos, se pausan los siguientes connects (sobre todo los de
        # fondo: espacio libre, datos compartidos, escaneos, autocompletado)
        # para no martillear el servidor con la credencial mala -- es justo
        # eso lo que hace que el NAS banee la IP por "contraseñas erróneas", y
        # con ella se cae también FileZilla, que sale por la misma IP. Se
        # suelta al guardar la conexión en Ajustes o al reintentar a mano
        # (ver new_ftp_client / _ftp_guard_* / clear_ftp_auth_block).
        self._ftp_auth_block = None
        self._ftp_auth_lock = threading.Lock()

    # ── Barra de estado ──

    def set_status(self, text: str, color: str = PENDING_COLOR) -> None:
        """Seguro desde cualquier hilo."""
        if threading.current_thread() is threading.main_thread():
            self.status.emit(text, color)
        else:
            ui(lambda: self.status.emit(text, color))

    # ── FTP ──

    def new_ftp_client(self):
        client = make_client(self.config.get("ftp_protocol", "ftp"))
        # Cablear el cortafuegos anti-baneo en el ÚNICO factory -- así cubre
        # los ~50 sitios que conectan (y AutoWatcher, que recibe este mismo
        # factory como ftp_factory) sin tocar ninguno.
        client._preflight = self._ftp_guard_preflight
        client._on_auth_fail = self._ftp_guard_auth_fail
        return client

    #: Pasado este tiempo desde el último rechazo de credenciales se permite
    #: UN reintento (si vuelve a fallar, se rearma): así un fallo puntual se
    #: cura solo y, aun con la contraseña mal, se martillea como mucho una vez
    #: cada cuarto de hora en vez de en cada ciclo de fondo.
    _AUTH_BLOCK_RETRY_AFTER = 900   # s

    def _ftp_guard_preflight(self):
        """Motivo por el que NO conectar ahora (una conexión anterior falló
        por credenciales y seguimos pausados), o None para conectar."""
        with self._ftp_auth_lock:
            blk = self._ftp_auth_block
            if blk is None:
                return None
            if time.time() - blk.get("ts", 0) >= self._AUTH_BLOCK_RETRY_AFTER:
                # Ventana cumplida: se deja pasar un reintento. Si vuelve a
                # fallar, _ftp_guard_auth_fail lo rearma con ts nuevo.
                self._ftp_auth_block = None
                return None
        return ("Conexión en pausa: la última vez el servidor rechazó usuario o "
                "contraseña. Corrígelos en Ajustes → Conexión (y desbloquea tu "
                "IP en el servidor si quedó bloqueada).")

    def _ftp_guard_auth_fail(self, host):
        """Lo llama el cliente tras un fallo de AUTENTICACIÓN (no un fallo de
        red): arma el pestillo para que no se vuelva a intentar hasta que el
        usuario corrija la contraseña."""
        with self._ftp_auth_lock:
            first = self._ftp_auth_block is None
            self._ftp_auth_block = {"ts": time.time(), "host": host}
        if first:
            _log.warning("Conexión pausada: el servidor rechazó las credenciales "
                         "(host=%s) -- no se reintenta hasta corregirlas", host)
            self.set_status(
                "Conexión pausada: usuario o contraseña del servidor incorrectos "
                "-- corrígelos en Ajustes → Conexión", ERROR_COLOR)

    def clear_ftp_auth_block(self) -> bool:
        """Suelta el pestillo (al guardar la conexión o reintentar a mano).
        Devuelve True si estaba armado."""
        with self._ftp_auth_lock:
            was = self._ftp_auth_block is not None
            self._ftp_auth_block = None
        return was

    def connect_ftp(self):
        """Conexión propia y nueva (nunca compartida entre hilos), o None si
        no hay FTP configurado o no se pudo conectar. Quien la recibe hace
        disconnect()."""
        if not self.config.get("ftp_host", ""):
            return None
        ftp = self.new_ftp_client()
        try:
            ok, _msg = ftp.connect(
                self.config.get("ftp_host", ""), int(self.config.get("ftp_port", 21)),
                self.config.get("ftp_user", ""), self.config.get("ftp_password", ""),
                self.config.get("ftp_use_tls", False))
        except Exception:
            ok = False
        if not ok:
            try:
                ftp.disconnect()
            except Exception:
                pass
            return None
        return ftp

    def existing_series_path(self, r: dict, ftp=None, use_cache_only: bool = False) -> str:
        """Ruta "raíz/carpeta" ya existente en el FTP para la serie *r*, o
        "" -- mismo emparejamiento que la subida y AutoWatcher
        (core.ftp_categories.find_existing_category_folder), con el nombre
        real de carpeta del servidor de medios si se conoce. Con
        use_cache_only=False lista de verdad (llamar desde un hilo, con una
        conexión *ftp* propia)."""
        from core.ftp_categories import find_existing_category_folder
        cats = (self.config.get("ftp_categories", {}) or {}).get("tv", [])

        def dir_lookup(root):
            with self._ftp_dir_lock:
                cached = self._ftp_dir_cache.get(root)
            if cached:
                return cached
            if use_cache_only or ftp is None:
                return None
            # Dos listados unidos: un único NLST a veces vuelve incompleto
            # sin error en algunos servidores (ver la versión Tk).
            first = set(ftp.list_dirs(root) or [])
            second = set(ftp.list_dirs(root) or [])
            dirs = list(first | second)
            with self._ftp_dir_lock:
                self._ftp_dir_cache[root] = dirs
            return dirs

        year = (r.get("first_air_date") or "")[:4]
        try:
            category, folder = find_existing_category_folder(
                cats, r.get("name", ""), r.get("folder_name"), dir_lookup,
                known_year=year if year.isdigit() else None)
        except Exception:
            _log.warning("Ruta de '%s' en el FTP: fallo al buscarla", r.get("name"), exc_info=True)
            return ""
        if not category or not folder:
            return ""
        return f"{category.get('root', '').rstrip('/')}/{folder}"

    def shared_path(self, key: str) -> str:
        """Ruta remota de un archivo compartido (ver core/shared_data.py) o
        "" si no hay carpeta compartida configurada."""
        folder = self.config.get("shared_data_ftp_path", "").strip()
        if not folder:
            return ""
        return f"{folder.rstrip('/')}/{shared_data.filename(key)}"

    def _throttled(self, key: str) -> bool:
        now = time.time()
        if now - self._last_sync.get(key, 0) < self._SYNC_MIN_INTERVAL:
            return True
        self._last_sync[key] = now
        return False

    def _read_modify_write(self, key: str, transform, on_merged) -> None:
        """Descarga el JSON compartido FRESCO, le aplica *transform* y lo
        vuelve a subir (minimiza la carrera con otros clientes); llama a
        *on_merged(merged)* en el hilo de la interfaz si se subió. Si el
        remoto existe pero no se puede leer, no se toca (read_shared_json)."""
        remote_path = self.shared_path(key)
        if not remote_path:
            return

        def worker():
            ftp = self.connect_ftp()
            if ftp is None:
                return
            try:
                data, _new = shared_data.read_shared_json(ftp, remote_path, "dict")
                if data is None:
                    return
                merged = transform(data)
                payload = json.dumps(merged, ensure_ascii=False, indent=2).encode("utf-8")
                up_ok, _m = ftp.upload_bytes(payload, remote_path)
                if up_ok:
                    ui(lambda: on_merged(merged))
            finally:
                ftp.disconnect()
        run_in_thread(worker)

    def _fetch_shared(self, key: str, on_data) -> None:
        remote_path = self.shared_path(key)
        if not remote_path:
            return

        def worker():
            ftp = self.connect_ftp()
            if ftp is None:
                return
            try:
                data, is_new = shared_data.read_shared_json(ftp, remote_path, "dict")
            finally:
                ftp.disconnect()
            if data is not None and not is_new:
                ui(lambda: on_data(data))
        run_in_thread(worker)

    # ── Cambios pendientes de subir (core/shared_pending.py) ──

    def _queue_shared_change(self, key: str, op: str, args, on_merged) -> None:
        """Apunta el cambio como pendiente (en disco) y lo sube: si la
        subida falla, la próxima sincronización lo vuelve a aplicar en vez
        de perderlo bajo la copia del servidor."""
        from core import shared_pending
        shared_pending.add(key, op, args)
        self._push_pending(key, on_merged)

    def _push_pending(self, key: str, on_merged) -> None:
        from core import shared_pending
        items = shared_pending.pending(key)

        def done(merged):
            shared_pending.confirm(key, items)
            on_merged(merged)
        self._read_modify_write(key, lambda d: shared_pending.replay(key, d, items), done)

    def _sync_shared_with_pending(self, key: str, on_merged) -> None:
        """Sin pendientes, solo leer; con pendientes, aplicarlos sobre lo
        del servidor y subirlo (lo que se quedó sin subir antes)."""
        from core import shared_pending
        if shared_pending.pending(key):
            self._push_pending(key, on_merged)
        else:
            self._fetch_shared(key, on_merged)

    # ── Favoritos ──

    def is_favorite(self, media_type: str, tmdb_id) -> bool:
        from core.favorites import is_favorite
        return is_favorite(self.favorites, media_type, tmdb_id)

    def favorite_tooltip(self, media_type: str, tmdb_id) -> str:
        if not self.is_favorite(media_type, tmdb_id):
            return "Añadir a favoritos"
        return "Quitar de favoritos" + self.favorite_attribution(media_type, tmdb_id)

    def favorite_attribution(self, media_type: str, tmdb_id) -> str:
        """Sufijo " Marcado por X el <fecha>." (o "" si no consta)."""
        from core.favorites import favorite_info
        info = favorite_info(self.favorites, media_type, tmdb_id)
        return _attribution("Marcado", info.get("added_by"), info.get("added_at"))

    def toggle_favorite(self, media_type: str, tmdb_id, name: str) -> None:
        """Optimista en local y luego sincroniza con el FTP (mismo patrón que
        App._toggle_favorite de la versión Tk)."""
        from core.favorites import add_favorite, remove_favorite, save_local_cache
        if not self.is_favorite(media_type, tmdb_id):
            op = add_favorite
            args = (media_type, tmdb_id, name, self.config.get("app_user_name", "").strip(), int(time.time()))
        else:
            op, args = remove_favorite, (media_type, tmdb_id)
        self.favorites = op(self.favorites, *args)
        save_local_cache(self.favorites)
        self.favorites_changed.emit()
        self._queue_shared_change("favoritos", "add" if op is add_favorite else "remove", args,
                                  self._apply_synced_favorites)

    def _apply_synced_favorites(self, merged: dict) -> None:
        from core.favorites import save_local_cache
        from core import shared_pending
        # Lo que aún no llegó al servidor se queda puesto encima.
        merged = shared_pending.replay("favoritos", merged, shared_pending.pending("favoritos"))
        if merged == self.favorites:
            return
        self.favorites = merged
        save_local_cache(self.favorites)
        self.favorites_changed.emit()

    def sync_favorites(self) -> None:
        if not self._throttled("favoritos"):
            self._sync_shared_with_pending("favoritos", self._apply_synced_favorites)

    # ── Reservas ──

    def is_reserved(self, media_type: str, tmdb_id) -> bool:
        from core.reservations import is_reserved
        return is_reserved(self.reservations, media_type, tmdb_id)

    def reservation_tooltip(self, media_type: str, tmdb_id) -> str:
        if not self.is_reserved(media_type, tmdb_id):
            return "Reservar: protege del borrado"
        return "Quitar reserva" + self.reservation_attribution(media_type, tmdb_id)

    def reservation_attribution(self, media_type: str, tmdb_id) -> str:
        """Sufijo con quién reservó y cuándo, y que solo esa persona la suelta."""
        from core.reservations import reserved_by, reserved_at
        owner = (reserved_by(self.reservations, media_type, tmdb_id) or "").strip()
        text = _attribution("Reservado", owner, reserved_at(self.reservations, media_type, tmdb_id))
        if owner:
            text += f" Solo {owner} puede soltarla."
        return text

    def best_known_size_bytes(self, media_type: str, tmdb_id, fallback_bytes: int = 0) -> int:
        """Tamaño real de la carpeta completa si "Liberar espacio" lo tiene en
        su caché de último análisis (ver App._best_known_size_bytes)."""
        try:
            from core.cleanup_candidates_cache import load_cache
            for it in (load_cache() or {}).get("items", []):
                if it.media_type == media_type and it.tmdb_id == tmdb_id:
                    return it.size_bytes
        except Exception:
            pass
        return fallback_bytes

    def toggle_reservation(self, parent, media_type: str, tmdb_id, name: str, size_bytes: int) -> None:
        """Igual que favoritos, más dos comprobaciones: hace falta "Tu
        nombre" (a quién cargar la cuota) y, al reservar, sitio en la cuota;
        al liberar, solo quien la reservó."""
        from core.reservations import (add_reservation, remove_reservation, fits_in_quota,
                                       remaining_bytes, reserved_by, save_local_cache)
        user = self.config.get("app_user_name", "").strip()
        if not user:
            QMessageBox.warning(parent, "Falta tu nombre",
                                "Configura \"Tu nombre\" en Ajustes → Conexión FTP antes de reservar "
                                "espacio, así se sabe a quién cargarle la cuota.")
            return
        quota_bytes = int(self.config.get("reservation_quota_gb", 100)) * 1024 ** 3
        if not self.is_reserved(media_type, tmdb_id):
            if not fits_in_quota(self.reservations, user, size_bytes, quota_bytes):
                remaining_gb = remaining_bytes(self.reservations, user, quota_bytes) / (1024 ** 3)
                QMessageBox.warning(parent, "Cuota de reservas agotada",
                                    f"Te quedan {remaining_gb:.1f}GB libres de tu cuota de "
                                    f"{quota_bytes / 1024 ** 3:.0f}GB -- \"{name}\" no cabe. Libera "
                                    "alguna reserva antes de añadir otra.")
                return
            op, args = add_reservation, (media_type, tmdb_id, name, size_bytes, user, int(time.time()))
        else:
            owner = reserved_by(self.reservations, media_type, tmdb_id)
            if owner and owner != user:
                QMessageBox.warning(parent, "Reservado por otra persona",
                                    f"\"{name}\" lo reservó {owner} -- solo esa persona puede liberarlo.")
                return
            op, args = remove_reservation, (media_type, tmdb_id)
        self.reservations = op(self.reservations, *args)
        save_local_cache(self.reservations)
        self.reservations_changed.emit()
        self._queue_shared_change("reservas", "add" if op is add_reservation else "remove", args,
                                  self._apply_synced_reservations)

    def _apply_synced_reservations(self, merged: dict) -> None:
        from core.reservations import save_local_cache
        from core import shared_pending
        # Lo que aún no llegó al servidor se queda puesto encima.
        merged = shared_pending.replay("reservas", merged, shared_pending.pending("reservas"))
        if merged == self.reservations:
            return
        self.reservations = merged
        save_local_cache(self.reservations)
        self.reservations_changed.emit()

    def sync_reservations(self) -> None:
        if not self._throttled("reservas"):
            self._sync_shared_with_pending("reservas", self._apply_synced_reservations)

    # ── Episodios que faltan (caché compartida) ──

    def sync_missing_episodes(self) -> None:
        """Fusiona la caché compartida sobre el mirror local (conservando lo
        personal, ver merge_remote_into_local) y avisa si cambió."""
        if self._throttled("episodios_que_faltan"):
            return

        def _apply(remote_cache):
            from core.missing_episodes_cache import update_cache, merge_remote_into_local

            def _merge(cache):
                merged = merge_remote_into_local(cache, remote_cache)
                if merged == cache:
                    return False
                cache.clear()
                cache.update(merged)
                return True
            try:
                # Sin diario: trae datos completos, no un cambio puntual.
                changed = update_cache(_merge, journal=False)
            except Exception:
                _log.warning("Episodios que faltan (Qt): no se pudo guardar el mirror local", exc_info=True)
                return
            if changed:
                self.missing_cache_changed.emit()
        self._fetch_shared("episodios_que_faltan", _apply)

    # ── Episodios que faltan: ignorados, comunes a todos (core/missing_ep_ignored.py) ──

    def set_missing_ignored(self, changes: list) -> None:
        """*changes*: [(tmdb_id, temporada|None, episodio|None, ignorado[, hasta])],
        *hasta* = epoch de caducidad (0 o ausente: para siempre). Se
        apuntan en local (y en la caché) al momento y luego se fusionan con
        el archivo compartido."""
        from core import missing_ep_ignored as ign
        from core.missing_episodes_cache import update_cache
        by = self.config.get("app_user_name", "").strip()
        marks = ign.load_marks()
        now = time.time()
        for change in changes or []:
            tmdb_id, season, episode, on = change[:4]
            until = change[4] if len(change) > 4 else 0
            marks = ign.set_mark(marks, tmdb_id, season, episode, on=on, by=by, now=now, until=until)
        ign.save_marks(marks)
        try:
            update_cache(lambda c: True, journal=False)   # rellena los campos desde las marcas
        except Exception:
            _log.warning("Ignorados: no se pudo actualizar la caché local", exc_info=True)
        self._last_sync.pop("episodios_ignorados", None)
        self.sync_missing_ignored()

    def sync_missing_ignored(self) -> None:
        """Fusiona las marcas locales con las compartidas (gana la más
        reciente de cada una), sube el resultado si el servidor no lo tenía
        y avisa a la pestaña si cambió algo aquí."""
        if self._throttled("episodios_ignorados"):
            return
        remote_path = self.shared_path("episodios_ignorados")
        if not remote_path:
            return

        def worker():
            from core import missing_ep_ignored as ign
            ftp = self.connect_ftp()
            if ftp is None:
                return
            try:
                remote, _new = shared_data.read_shared_json(ftp, remote_path, "dict")
                if remote is None:
                    return   # existe pero no se pudo leer: no pisarlo
                merged = ign.merge(remote, ign.load_marks())
                if merged != remote:
                    payload = json.dumps(merged, ensure_ascii=False, indent=1).encode("utf-8")
                    up_ok, msg = ftp.upload_bytes(payload, remote_path)
                    if not up_ok:
                        _log.warning("Ignorados: no se pudo subir el archivo compartido (%s)", msg)
            except Exception:
                _log.warning("Ignorados: fallo al sincronizar", exc_info=True)
                return
            finally:
                ftp.disconnect()
            ui(lambda: self._apply_missing_ignored(merged))
        run_in_thread(worker)

    def missing_ignored_note(self, tmdb_id, season=None, episode=None) -> str:
        """" Ignorado por X el <fecha>[, vuelve a contar el <fecha>]." para
        los tooltips, o "" si no consta."""
        from core import missing_ep_ignored as ign
        try:
            return ign.describe(ign.get_mark(ign.load_marks(), tmdb_id, season, episode))
        except Exception:
            return ""

    def _apply_missing_ignored(self, merged: dict) -> None:
        from core import missing_ep_ignored as ign
        from core.missing_episodes_cache import update_cache
        # Se vuelve a fusionar con lo local: pudo cambiar mientras tanto.
        local = ign.load_marks()
        new = ign.merge(local, merged)
        if new == local:
            return
        ign.save_marks(new)
        try:
            update_cache(lambda c: True, journal=False)
        except Exception:
            _log.warning("Ignorados: no se pudo actualizar la caché local", exc_info=True)
        self.missing_cache_changed.emit()

    def push_missing_episodes(self) -> None:
        """Comparte la caché local actual, sin los campos personales."""
        remote_path = self.shared_path("episodios_que_faltan")
        if not remote_path:
            return

        def worker():
            from core.missing_episodes_cache import load_cache, strip_personal_fields
            ftp = self.connect_ftp()
            if ftp is None:
                return
            try:
                payload = strip_personal_fields(load_cache())
                data = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
                up_ok, msg = ftp.upload_bytes(data, remote_path)
                if not up_ok:
                    _log.warning("Episodios que faltan (Qt): no se pudo subir la caché compartida (%s)", msg)
            finally:
                ftp.disconnect()
        run_in_thread(worker)

    # ── Veredictos de doblaje de la IA, compartidos (core/shared_dub_verdicts.py) ──

    def fetch_shared_dub_verdicts(self, on_data) -> None:
        if not self._throttled("doblaje_ia"):
            self._fetch_shared("doblaje_ia", on_data)

    def push_shared_dub_verdict(self, tmdb_id, verdict: dict, on_merged) -> None:
        """Solo tras una consulta MANUAL a la IA (nunca desde la de lotes)."""
        from core.shared_dub_verdicts import set_verdict
        user = self.config.get("app_user_name", "")
        self._read_modify_write("doblaje_ia", lambda d: set_verdict(d, tmdb_id, verdict, user), on_merged)

    # ── Enlaces ──

    def open_custom_link(self, template: str, variables: dict, background: bool = False) -> None:
        """Abre la URL en el navegador o, si el enlace es "en segundo plano",
        hace un GET silencioso (webhooks de Sonarr/Radarr...)."""
        from core.custom_links import build_link_url
        url = build_link_url(template, variables)
        if not url:
            return
        if not background:
            webbrowser.open(url)
            return
        self.set_status(f"Ejecutando en segundo plano: {url}")

        def worker():
            try:
                resp = requests.get(url, timeout=10)
            except Exception as e:
                self.set_status(f"Enlace en segundo plano falló: {e}", ERROR_COLOR)
                return
            if resp.status_code < 400:
                self.set_status("✓ Enlace en segundo plano completado", SUCCESS_COLOR)
            else:
                self.set_status(f"Enlace en segundo plano devolvió {resp.status_code}", WARNING_COLOR)
        run_in_thread(worker)

    def open_in_media_server(self, source: str, server_id) -> None:
        if not server_id:
            self.set_status("No se pudo abrir: vuelve a analizar para que esta serie tenga el "
                            "enlace guardado", WARNING_COLOR)
            return
        if source == "jellyfin":
            host = self.config.get("jellyfin_host", "").rstrip("/")
            if host:
                webbrowser.open(f"{host}/web/#/details?id={server_id}")
            return
        if source == "plex":
            host = self.config.get("plex_host", "").rstrip("/")
            token = self.config.get("plex_token", "")
            if not host or not token:
                return
            self.set_status("Abriendo en Plex...")

            def worker():
                from core.media_server_refresh import get_plex_machine_identifier
                machine_id = get_plex_machine_identifier(host, token)
                if not machine_id:
                    self.set_status("No se pudo conectar con Plex para abrir el enlace", ERROR_COLOR)
                    return
                webbrowser.open(f"https://app.plex.tv/desktop/#!/server/{machine_id}/details"
                                f"?key=%2Flibrary%2Fmetadata%2F{server_id}")
                self.set_status("")
            run_in_thread(worker)


def _attribution(verb: str, by, ts) -> str:
    """Sufijo de tooltip "\\n<verb> por X el <fecha>." con lo que conste."""
    by = (by or "").strip()
    date = ""
    try:
        ts = int(ts or 0)
        if ts > 0:
            import datetime as _dt
            date = _dt.datetime.fromtimestamp(ts).strftime("%d/%m/%Y %H:%M")
    except (TypeError, ValueError, OSError, OverflowError):
        date = ""
    if by and date:
        return f"\n{verb} por {by} el {date}."
    if by:
        return f"\n{verb} por {by}."
    if date:
        return f"\n{verb} el {date}."
    return ""
