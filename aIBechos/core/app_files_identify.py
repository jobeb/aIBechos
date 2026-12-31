"""
Archivos, parte de la identificación: buscar cada archivo (TMDB, libros,
cómics/manga, con apoyo de IA), el proveedor elegido a mano, asignar un
resultado a uno o varios archivos y renombrar en disco. Mixin de
FilesCoreMixin (ver core/app_files_core.py, que documenta los ganchos de
interfaz que usa).
"""

import difflib
import threading
from pathlib import Path

from core.api_client import MediaInfo, detect_episode, year_in_filename
from core.applog import get_logger
from core.mangadex_client import MangaDexClient
from core.renamer import build_name_for_media_info, rename_file
from core.status_colors import ERROR_COLOR, PENDING_COLOR, SUCCESS_COLOR, WARNING_COLOR

_log = get_logger("aIBechos.gui", "app.log")


class FilesIdentifyMixin:
    def _search_new_entries(self, entries: list):
        """Lanza búsqueda para los archivos recién añadidos (o
        reidentificados a mano, ver _set_book_comic_type) -- TMDB para
        vídeo, Google Books/ComicVine para libros/cómics (ver
        _search_entry). La API Key de TMDB solo hace falta si hay ALGÚN
        archivo de vídeo en el lote -- exigirla siempre bloqueaba
        identificar libros/cómics sin ninguna key de TMDB configurada."""
        if any(not e.is_book for e in entries) and not self.config_data.get("tmdb_api_key"):
            self._set_status("Configura tu API Key de TMDB en Configuración", WARNING_COLOR)
            return
        threading.Thread(
            target=self._search_all_worker,
            args=(entries,),
            daemon=True,
        ).start()

    def _search_all_worker(self, entries=None):
        from core.api_client import TMDBClient as _TMDBClient

        if entries is not None:
            pending = [e for e in entries if e.status not in ("renombrado", "subido")]
        else:
            pending = [e for e in self.files if e.status not in ("renombrado", "subido")]
        if not pending:
            return

        api_key = self.config_data["tmdb_api_key"]
        lang    = self.config_data.get("language", "es-ES")
        client  = _TMDBClient(api_key)
        client.set_language(lang)

        for entry in pending:
            # Marcar como buscando
            entry.status = "buscando"
            self.after(0, lambda e=entry: self._update_row(e))
            try:
                self._search_entry(entry, tmdb=client)
            except Exception as ex:
                entry.status    = "error"
                entry.error_msg = str(ex)
            self.after(0, lambda e=entry: self._update_row(e))

        n_ok = sum(1 for e in self.files if e.status == "listo")
        self.after(0, lambda: self._set_status(
            f"Búsqueda completada — {n_ok} encontrados", SUCCESS_COLOR))

    def _try_ai_fallback(self, entry, tmdb):
        """Último recurso cuando TMDB no encuentra nada con el título
        limpiado localmente: si el usuario activó el fallback de IA en
        Ajustes, le pide a la IA que identifique qué es ruido en el nombre
        de archivo. Si el título que resulta (usando nuestra propia
        detección de temporada/episodio + esos términos nuevos) SÍ encuentra
        resultado en TMDB, se aprenden esos términos para que la próxima vez
        no haga falta la IA. Si no ayuda, no se aprende nada -- evita que un
        despiste de la IA contamine la lista para futuros archivos.
        Devuelve (results, query, det) o None."""
        if not self.config_data.get("ai_fallback_enabled"):
            return None
        api_key = self.config_data.get("ai_api_key", "")
        if not api_key:
            return None
        from core.ai_title_fallback import guess_title_via_ai, resolve_model
        stem = entry.name[:-len(entry.ext)] if entry.ext else entry.name
        ai_result = guess_title_via_ai(stem, api_key, model=resolve_model(self.config_data))
        if not ai_result:
            return None
        retry_det = detect_episode(entry.name, extra_junk_terms=ai_result["junk_tokens"])
        retry_query = retry_det.get("title", "")
        if not retry_query:
            return None
        retry_results = tmdb.search_multi(retry_query)
        if not retry_results:
            return None
        from core.learned_terms import add_learned_terms
        add_learned_terms(ai_result["junk_tokens"])
        return retry_results, retry_query, retry_det

    def _search_entry(self, entry, tmdb=None):
        if entry.is_book:
            self._search_book_entry(entry)
            return
        if tmdb is None:
            tmdb = self.tmdb
        det   = entry.detected
        query = det.get("title", "")
        if not query:
            entry.status    = "error"
            entry.error_msg = "No se pudo detectar el nombre"
            _log.warning("Busqueda: no se pudo detectar nombre para %r", entry.name)
            return
        # prefer_type: el "1x05"/"S01E05" del nombre ya dice si es serie o
        # película -- sin pasarlo, mandaba la popularidad y un título que
        # existe como las dos cosas se resolvía siempre a favor de la
        # película (ver TMDBClient.search_multi).
        results = tmdb.search_multi(query, prefer_type=det.get("media_type", ""),
                                    year=year_in_filename(entry.name))
        if not results:
            fallback = self._try_ai_fallback(entry, tmdb)
            if fallback:
                results, query, det = fallback
                _log.info("Busqueda: '%s' sin resultados, la IA encontro '%s' para %r",
                          det.get("title", query), query, entry.name)
            else:
                entry.status    = "error"
                entry.error_msg = "Sin resultados en TMDB"
                _log.warning("Busqueda: sin resultados en TMDB para '%s' (%r)", query, entry.name)
                return
        top = results[0]

        # Calcular confianza: similitud entre el título detectado y el resultado TMDB
        result_title = (top.get("name", "") or top.get("title", "")).lower()
        confidence   = difflib.SequenceMatcher(None, query.lower(), result_title).ratio()
        entry.confidence = round(confidence * 100)

        info = tmdb.build_media_info(top, season=det.get("season"), episode=det.get("episode"))
        entry.media_info = info
        entry.new_name   = self._build_name(info, entry.ext)
        entry.status     = "listo"
        entry.error_msg  = ""
        _log.info("Busqueda: %r -> '%s' (confianza %d%%)", entry.name, entry.new_name, entry.confidence)
        # Igual que en la búsqueda manual: evita que un reintento automático
        # posterior de AutoWatcher pise este resultado si el archivo venía de
        # la carpeta vigilada y seguía fallando por su cuenta.
        self._mark_auto_processed(entry.path, "identificado_manual", entry.new_name)

    def _search_book_entry(self, entry):
        """Equivalente de _search_entry para libros/cómics -- despacha a
        OpenLibrary/Google Books o ComicVine según la extensión en vez de a
        TMDB (ver entry.is_book/is_comic, calculados una vez en
        FileEntry.__init__). La identificación en sí (incluida OpenLibrary
        como proveedor principal de libros con Google Books de apoyo, y la
        traducción de título vía IA para ComicVine con su caché) vive en
        core/book_identify.py, compartida con AutoWatcher (Modo Automático)
        -- aquí solo se asigna el resultado a la fila y se registra en el
        log de la GUI."""
        from core.book_identify import identify_book_or_comic
        result = identify_book_or_comic(
            entry.detected, entry.is_comic, self.comicvine, self.book_client,
            openlibrary_client=self.openlibrary_client,
            ai_fallback_enabled=self.config_data.get("ai_fallback_enabled", False),
            ai_api_key=self.config_data.get("ai_api_key", ""),
            ai_model=(self.config_data.get("ai_model", "") or "").strip())
        if result.error:
            entry.status    = "error"
            entry.error_msg = result.error
            _log.warning("Busqueda: %s para '%s' (%r)", result.error, result.used_query, entry.name)
            return
        entry.confidence = result.confidence
        entry.media_info = result.media_info
        entry.new_name   = self._build_name(result.media_info, entry.ext)
        entry.status     = "listo"
        entry.error_msg  = ""
        if result.provider and not entry.is_comic:
            _log.info("Busqueda: identificado vía %s para %r", result.provider, entry.name)
        if result.translated_via_ai:
            _log.info("Busqueda: sin resultados en ComicVine, la IA tradujo a '%s' para %r",
                      result.used_query, entry.name)
        _log.info("Busqueda: %r -> '%s' (confianza %d%%)", entry.name, entry.new_name, entry.confidence)
        self._mark_auto_processed(entry.path, "identificado_manual", entry.new_name)

    def _build_name(self, info, ext):
        templates = {k: self.config_data.get(k) for k in (
            "movie_template", "anime_template", "comic_template",
            "libro_template", "tv_template")}
        return build_name_for_media_info(info, ext, templates)

    def _label_for_result(self, r: dict) -> str:
        """Etiqueta del desplegable de resultados -- cada origen
        (TMDB/OpenLibrary/Google Books/ComicVine, ver self._results_kind)
        devuelve el título/año en un sitio distinto de su JSON."""
        if self._results_kind == "openlibrary":
            name = r.get("title", "")
            year = str(r.get("first_publish_year", "") or "")
            return f"{name} ({year}) [libro-OL]"
        if self._results_kind == "book":
            info = r.get("volumeInfo", {}) or {}
            name = info.get("title", "")
            year = (info.get("publishedDate", "") or "")[:4]
            return f"{name} ({year}) [libro]"
        if self._results_kind == "comic":
            name = (r.get("volume") or {}).get("name") or r.get("name", "")
            year = str(r.get("start_year", "") or "")
            return f"{name} ({year}) [cómic]"
        if self._results_kind == "mangadex":
            attrs = r.get("attributes", {}) or {}
            name = MangaDexClient._first_localized(attrs.get("title", {}))
            year = str(attrs.get("year", "") or "")
            return f"{name} ({year}) [MangaDex]"
        if self._results_kind == "anilist":
            t = r.get("title", {}) or {}
            name = t.get("english") or t.get("romaji") or t.get("native") or ""
            year = str((r.get("startDate") or {}).get("year", "") or "")
            return f"{name} ({year}) [AniList]"
        if self._results_kind == "kitsu":
            attrs = r.get("attributes", {}) or {}
            name = attrs.get("canonicalTitle") or (attrs.get("titles") or {}).get("en") or ""
            year = (attrs.get("startDate") or "")[:4]
            return f"{name} ({year}) [Kitsu]"
        if r.get("media_type") == "tv":
            name = r.get("name", "")
            year = (r.get("first_air_date", "") or "")[:4]
        else:
            name = r.get("title", "")
            year = (r.get("release_date", "") or "")[:4]
        return f"{name} ({year}) [{r.get('media_type', '')}]"

    def _build_info_from_result(self, result: dict, det: dict) -> MediaInfo:
        """Construye el MediaInfo a partir de un resultado crudo, según qué
        cliente lo produjo (self._results_kind) -- usado tanto al
        previsualizar (_preview_result) como al asignar
        (_assign_selected_result)."""
        if self._results_kind == "openlibrary":
            return self.openlibrary_client.build_book_info(result)
        if self._results_kind == "book":
            return self.book_client.build_book_info(result)
        if self._results_kind == "comic":
            return self.comicvine.build_comic_info(result, episode=det.get("episode"))
        if self._results_kind == "mangadex":
            return self.mangadex_client.build_manga_info(result, episode=det.get("episode"))
        if self._results_kind == "anilist":
            return self.anilist_client.build_manga_info(result, episode=det.get("episode"))
        if self._results_kind == "kitsu":
            return self.kitsu_client.build_manga_info(result, episode=det.get("episode"))
        return self.tmdb.build_media_info(result, season=det.get("season"), episode=det.get("episode"))

    def _assign_to_selection_worker(self, result, targets, also_upload: bool = False):
        """Aplica *result* a cada archivo de *targets* (varios marcados con
        Ctrl/Shift+clic) -- cada uno conserva su propio episodio/número de
        capítulo ya detectado de su nombre (entry.detected), solo se
        comparte la serie/título/portada. Omite (sin aplicar a la fuerza)
        los archivos cuyo tipo no coincide con el del resultado elegido
        (p.ej. un vídeo mezclado por error en una selección de cómics).

        also_upload=True encola (_upload_one) cada archivo que sí se
        asignó -- en orden, desde el hilo principal (ver _finish más
        abajo): _upload_one ya sabe si debe empezar la subida al momento
        o encolarla si otra ya está en marcha, así que llamarlo varias
        veces seguidas para varios archivos ya reparte correctamente entre
        "empieza este" y "el resto a la cola", sin lógica nueva."""
        kind = self._results_kind
        ok, skipped = 0, 0
        ok_entries = []
        for entry in targets:
            matches = (
                (kind in ("comic", "mangadex", "anilist", "kitsu") and entry.is_comic) or
                (kind in ("openlibrary", "book") and entry.is_book and not entry.is_comic) or
                (kind == "tmdb" and not entry.is_book)
            )
            if not matches:
                skipped += 1
                continue
            info = self._build_info_from_result(result, entry.detected)
            entry.media_info = info
            entry.new_name   = self._build_name(info, entry.ext)
            entry.status     = "listo"
            entry.error_msg  = ""
            entry._stale_checked = False
            self._mark_auto_processed(entry.path, "identificado_manual", entry.new_name)
            ok += 1
            ok_entries.append(entry)
            self.after(0, lambda e=entry: self._update_row(e))

        def _finish(ok=ok, skipped=skipped):
            msg = f"Asignado a {ok} archivo(s)"
            if skipped:
                msg += f" -- {skipped} omitido(s) por tipo distinto"
            self._set_status(msg, SUCCESS_COLOR if ok else WARNING_COLOR)
            if self._selected_entry in targets:
                self._update_detail(self._selected_entry)
            if also_upload:
                for e in ok_entries:
                    self._upload_one(e)
        self.after(0, _finish)

    # ── Reasignar (corregir identificación de algo YA subido) ──

    def _entry_for_history_reassign(self, rec: dict):
        """Para "Reasignar" desde Historial: devuelve la entrada de Archivos
        de esta subida -- la que ya esté en la lista, o una nueva (estado
        "subido") creada a partir del registro -- lista para seleccionarla y
        corregir su identificación. Dónde está en el servidor lo resuelve
        luego _reassign_uploaded_worker leyendo el propio historial
        (upload_record casa por ruta local o por nombre). None si el
        registro no trae ni ruta local ni nombre aprovechables.

        El archivo local puede ya no existir (p.ej. "Eliminar original" tras
        subir): el movimiento en el servidor no lo necesita, y el renombrado
        en local se salta solo si no está (ver _reassign_local_rename)."""
        from core.file_entry import FileEntry
        from core.path_key import canon_path

        local_path = (rec.get("local_path") or "").strip()
        filename = (rec.get("filename") or "").strip()
        if not local_path and not filename:
            return None
        want_key = None
        if local_path:
            try:
                want_key = canon_path(local_path)
            except Exception:
                want_key = None
        for e in self.files:
            try:
                same = (want_key is not None and e.path_key == want_key) or \
                       (filename and e.name == filename)
            except Exception:
                same = False
            if same:
                e.status = "subido"
                return e
        entry = FileEntry(local_path or filename)
        entry.status = "subido"
        self.files.append(entry)
        self._refresh_table()
        self._autosave_session()
        return entry

    def _reassign_uploaded(self, result, entry):
        """Botón "Reasignar" (sustituye a "Asignar y subir" cuando el
        archivo ya está subido): corrige la identificación y MUEVE/renombra
        el archivo que ya está en el servidor a su carpeta y nombre
        correctos, en vez de subir una copia nueva. Lanza el worker en un
        hilo (toca red y puede abrir diálogos de confirmación)."""
        threading.Thread(target=self._reassign_uploaded_worker,
                          args=(result, entry), daemon=True).start()

    def _reassign_uploaded_worker(self, result, entry):
        """Corre en un hilo. Pasos:
        1. Localiza dónde está el archivo en el servidor (historial de
           subidas: el campo "remote" guarda la ruta completa de cada una).
        2. Corrige la identificación del archivo (igual que Asignar).
        3. Calcula el destino nuevo con _upload_target (misma lógica de
           categoría/carpeta/plantilla que una subida normal).
        4. Mueve en el servidor: RNFR/RNTO si es el mismo disco; si eso
           falla (otro disco), descarga + resube + borra el original.
        5. Renombra también el archivo local si sigue en disco.
        6. Apunta el movimiento en el historial y refresca Jellyfin/Plex."""
        import re as _re
        from core.app_files_upload import _UploadTargetError
        from core.file_entry import upload_record
        from core.fmt import fmt_size as _fmt_size

        old_name = entry.name
        rec = upload_record(self._load_history(), entry)
        old_remote = _re.sub(r"/{2,}", "/", (rec.get("remote") if rec else "") or "").strip()

        # 2. Corregir la identificación (datos en el hilo; refresco de UI con after)
        info = self._build_info_from_result(result, entry.detected)
        new_name = self._build_name(info, entry.ext)
        entry.media_info = info
        entry.new_name = new_name
        entry.error_msg = ""
        entry._stale_checked = False
        entry._duplicate_checked = False
        entry._conflict_policy = None
        entry._conflict_dup = None
        entry.ftp_status = "Reasignando…"
        self._mark_auto_processed(entry.path, "identificado_manual", new_name)
        self.after(0, lambda e=entry: self._update_row(e))
        self.after(0, lambda e=entry: self._update_detail(e))

        if not old_remote or "/" not in old_remote:
            self.after(0, lambda t=info.title: self._set_status(
                f"Identificación corregida: {t}. No consta dónde está en el servidor "
                f"— súbelo a mano desde Archivos.", WARNING_COLOR))
            self._reassign_local_rename(entry, new_name)
            self.after(0, lambda e=entry: self._reassign_restore_row(e))
            return

        own_ftp = self._new_ftp_client()
        try:
            port = int(self.config_data.get("ftp_port", 21))
        except (TypeError, ValueError):
            port = 21
        ok, msg = own_ftp.connect(
            self.config_data.get("ftp_host", ""), port,
            self.config_data.get("ftp_user", ""), self.config_data.get("ftp_password", ""),
            self.config_data.get("ftp_use_tls", False))
        if not ok:
            self.after(0, lambda m=msg: self._set_status(f"No se pudo conectar: {m}", ERROR_COLOR))
            self._reassign_local_rename(entry, new_name)
            self.after(0, lambda e=entry: self._reassign_restore_row(e))
            return

        moved = False
        new_remote = ""
        size = 0
        try:
            try:
                _root, new_dir, new_filename, new_remote = self._upload_target(entry, own_ftp)
            except _UploadTargetError as e:
                self.after(0, lambda err=e.error_msg: self._set_status(
                    f"No se pudo calcular la carpeta correcta: {err}", ERROR_COLOR))
                self._reassign_local_rename(entry, new_name)
                self.after(0, lambda en=entry: self._reassign_restore_row(en))
                return
            new_remote = _re.sub(r"/{2,}", "/", new_remote)

            if old_remote == new_remote:
                self.after(0, lambda t=info.title: self._set_status(
                    f"Ya estaba en la carpeta correcta: {t}", SUCCESS_COLOR))
                self._reassign_local_rename(entry, new_name)
                self.after(0, lambda e=entry: self._reassign_restore_row(e))
                return

            old_size = own_ftp.get_remote_size(old_remote)
            if old_size is None:
                self.after(0, lambda o=old_remote: self._set_status(
                    f"Identificación corregida, pero el archivo ya no está en {o} "
                    f"— súbelo a mano si hace falta.", WARNING_COLOR))
                self._reassign_local_rename(entry, new_name)
                self.after(0, lambda e=entry: self._reassign_restore_row(e))
                return
            size = old_size

            # ¿Ya hay algo con ese nombre en el destino correcto?
            if own_ftp.get_remote_size(new_remote) is not None:
                res = self._ask_gui(
                    lambda nf=new_remote: self._make_overwrite_dialog(
                        nf, title="Ya existe en el destino",
                        message="En la carpeta correcta ya hay un archivo con ese nombre:",
                        overwrite_label="Sustituir", show_all_button=False),
                    "reassign-overwrite")
                if res != "overwrite":
                    self.after(0, lambda: self._set_status("Reasignación cancelada", WARNING_COLOR))
                    self.after(0, lambda e=entry: self._reassign_restore_row(e))
                    return
                try:
                    own_ftp.delete_file(new_remote)   # RNFR/RNTO no pisa un destino existente
                except Exception:
                    pass

            self.after(0, lambda d=new_dir: self._set_status(
                f"Moviendo en el servidor a {d}…", PENDING_COLOR))
            moved, move_msg = self._move_remote_file(own_ftp, old_remote, new_dir, new_filename, entry)
            if not moved:
                entry.error_msg = move_msg
                self.after(0, lambda m=move_msg: self._set_status(
                    f"No se pudo mover en el servidor: {m}", ERROR_COLOR))
                self.after(0, lambda e=entry: self._reassign_restore_row(e))
                return
            self._cleanup_empty_remote_dirs(own_ftp, old_remote.rsplit("/", 1)[0])
        finally:
            try:
                own_ftp.disconnect()
            except Exception:
                pass

        self._reassign_local_rename(entry, new_name)
        # Historial: filename = nombre original (cómo llegó), destino = ruta
        # nueva, old_remote = de dónde se movió. kind "reasignacion".
        try:
            self._save_history_entry(old_name, new_remote, "ok", size,
                                     local_path=entry.path, media_info=info,
                                     reassigned=True, old_remote=old_remote)
        except Exception:
            _log.warning("Reasignar: no se pudo apuntar en el historial", exc_info=True)
        _log.info("Reasignar: %r movido en el servidor %s -> %s", old_name, old_remote, new_remote)
        self.after(0, lambda e=entry: self._reassign_restore_row(e))
        self.after(0, lambda r=new_remote: self._set_status(f"Reasignado y movido: {r}", SUCCESS_COLOR))
        try:
            from core.media_server_refresh import trigger_refresh
            trigger_refresh(self.config_data, media_info=info)
        except Exception:
            pass
        self.after(0, lambda mi=info: self._remove_uploaded_episode_from_missing_list(mi))
        self.after(0, lambda mi=info: self._remove_uploaded_movie_from_movies_list(mi))
        self.after(0, self._refresh_ftp_space)

    def _move_remote_file(self, ftp, old_remote: str, new_dir: str, new_filename: str, entry):
        """Mueve un archivo YA en el servidor a new_dir/new_filename.
        Primero RNFR/RNTO (instantáneo si origen y destino comparten disco);
        si falla (discos distintos), descarga a un temporal, lo resube al
        destino y solo borra el original si la copia nueva queda completa.
        Devuelve (ok, msg)."""
        import os
        import tempfile
        import time as _t
        from core.fmt import fmt_size as _fmt_size

        new_remote = f"{new_dir.rstrip('/')}/{new_filename}"
        ok, msg = ftp.ensure_remote_dir(new_dir)
        if not ok:
            return False, msg
        ok, msg = ftp.rename_file(old_remote, new_remote)
        if ok:
            return True, new_remote

        _log.info("Reasignar: el renombrado directo falló (%s); descargando+resubiendo (otro disco)", msg)
        ext = Path(new_filename).suffix
        tmp = Path(tempfile.gettempdir()) / f"aibechos_reassign_{os.getpid()}_{int(_t.time())}{ext}"
        try:
            self.after(0, lambda e=entry: self._ftp_row_set(e, "Descargando (otro disco)…", 0, 0))

            def dl_prog(n, e=entry):
                e.ftp_status = f"Descargando… {_fmt_size(n)}"

            ok, dmsg = ftp.download_file(old_remote, str(tmp), dl_prog)
            if not ok:
                return False, f"al descargar del servidor: {dmsg}"

            self.after(0, lambda e=entry: self._ftp_row_set(e, "Resubiendo al destino…", 0, 0))

            def up_prog(sent, total_b, spd, e=entry):
                p = sent / total_b if total_b > 0 else 0
                self.after(0, lambda pr=p, s=spd, en=e: self._ftp_row_live(en, pr, s))

            ok, umsg = ftp.upload_file(str(tmp), new_dir, up_prog,
                                       remote_filename=new_filename, try_resume=False)
            if not ok:
                return False, f"al resubir al destino: {umsg}"

            local_size = tmp.stat().st_size
            new_size = ftp.get_remote_size(new_remote)
            if new_size is None or new_size < local_size:
                return False, "la copia en el destino no quedó completa; no se borra el original"
            ftp.delete_file(old_remote)
            return True, new_remote
        finally:
            try:
                if tmp.exists():
                    tmp.unlink()
            except Exception:
                pass

    def _cleanup_empty_remote_dirs(self, ftp, start_dir: str):
        """Borra carpetas que queden VACÍAS tras mover el archivo, desde
        start_dir hacia arriba (p.ej. la carpeta de temporada y luego la de
        la serie si se vacía), sin tocar jamás una raíz de categoría
        configurada ni nada por encima de ella. Ante cualquier duda (no se
        pudo listar), para -- nunca borra de más."""
        try:
            cats = self.config_data.get("ftp_categories", {"tv": [], "movie": [], "libro": []})
            roots = {(_c.get("root") or "").rstrip("/")
                     for _lst in cats.values() for _c in _lst if (_c.get("root") or "").strip()}
            d = (start_dir or "").rstrip("/")
            for _ in range(4):
                if not d or "/" not in d:
                    break
                # No tocar una raíz de categoría ni un ancestro suyo.
                if any(d == r or r.startswith(d + "/") for r in roots):
                    break
                files = ftp.list_files_checked(d)
                if files is None:
                    break   # no se pudo listar: no arriesgar
                if files or ftp.list_dirs(d):
                    break   # no está vacía
                try:
                    ftp._remove_remote_dir(d)
                except Exception:
                    break
                _log.info("Reasignar: carpeta vacía borrada %s", d)
                d = d.rsplit("/", 1)[0]
        except Exception:
            _log.warning("Reasignar: no se pudieron limpiar carpetas vacías de %s", start_dir, exc_info=True)

    def _reassign_local_rename(self, entry, new_name: str):
        """Renombra el archivo local al nombre nuevo si sigue en disco y
        "Renombrar en origen" está activo -- para que la copia local case
        con la del servidor tras una reasignación."""
        if not self.config_data.get("rename_local", True):
            return
        try:
            p = Path(entry.path)
            if not p.exists() or p.name == new_name:
                return
            ok, msg = rename_file(entry.path, new_name)
            if ok:
                entry.path = msg
                self._mark_auto_processed(entry.path, "subido", new_name)
            else:
                _log.info("Reasignar: no se renombró en local %s: %s", entry.path, msg)
        except Exception:
            _log.warning("Reasignar: fallo renombrando en local", exc_info=True)

    def _reassign_restore_row(self, entry):
        """Deja la fila como "Subido" tras una reasignación (con o sin
        movimiento), y refresca la ficha si es la que está a la vista."""
        entry.status = "subido"
        entry.ftp_progress = 1.0
        entry.ftp_status = "Subido"
        self._update_row(entry)
        if self._selected_entry is entry:
            self._update_detail(entry)

    def _rename_worker(self, entries):
        # "Renombrar archivos en origen" en Ajustes -- si está desactivado,
        # el botón "Renombrar" no debe tocar el disco para nada (igual que
        # ya hace AutoWatcher): el nombre calculado se queda listo para la
        # subida (con nombre limpio, si "Renombrar en destino" está
        # activado), pero el archivo original no se mueve ni se renombra.
        if not self.config_data.get("rename_local", True):
            for entry in entries:
                self.after(0, lambda e=entry: self._update_row(e))
            self.after(0, lambda: self._set_status(
                "Renombrado en origen desactivado en Ajustes -- se mantiene el nombre original en disco",
                WARNING_COLOR))
            return

        self._rename_overwrite_all = False   # cada tanda decide sus "todos"
        for entry in entries:
            ok, msg = rename_file(entry.path, entry.new_name)
            if not ok and msg.startswith("Ya existe:") and not self._rename_overwrite_all:
                # El destino ya existe en LOCAL (no en el servidor FTP — eso
                # es el otro diálogo, _OverwriteDialog para subidas). El
                # usuario está presente y ha pedido esto explícitamente
                # (botón "Renombrar"), así que aquí sí tiene sentido
                # preguntar en vez de fallar sin más, a diferencia del modo
                # automático desatendido.
                res = self._ask_gui(
                    lambda fn=entry.new_name: self._make_overwrite_dialog(
                        fn, title="El archivo ya existe en local",
                        message="Ya existe un archivo con ese nombre en la misma carpeta:"),
                    "rename-local")
                if res == "all":
                    self._rename_overwrite_all = True
                    ok, msg = rename_file(entry.path, entry.new_name, force_overwrite=True)
                elif res == "overwrite":
                    ok, msg = rename_file(entry.path, entry.new_name, force_overwrite=True)
                else:   # "skip" (o cerrado sin elegir)
                    entry.status    = "omitido"
                    entry.error_msg = "Omitido: ya existía un archivo local con ese nombre"
                    self.after(0, lambda e=entry: self._update_row(e))
                    continue
            elif not ok and msg.startswith("Ya existe:") and self._rename_overwrite_all:
                ok, msg = rename_file(entry.path, entry.new_name, force_overwrite=True)

            if ok:
                self._mark_auto_processed(entry.path, "renombrado", entry.new_name)
                entry.path   = msg
                entry.status = "renombrado"
            else:
                entry.status    = "error"
                entry.error_msg = msg
            self.after(0, lambda e=entry: self._update_row(e))
        self.after(0, self._sort_files_by_episode)
        self.after(0, lambda: self._set_status("Renombrado completado", SUCCESS_COLOR))

    def _effective_search_provider(self, entry) -> str:
        """Proveedor que se usaría de verdad ahora mismo: el del selector,
        o la cadena automática (cómic→ComicVine, libro→OpenLibrary, si no
        TMDB) con "auto"."""
        override = self._search_provider_override
        if override is not None and override != "auto":
            return override
        if entry is not None and getattr(entry, "is_comic", False):
            return "comicvine"
        if entry is not None and getattr(entry, "is_book", False):
            return "openlibrary"
        return "tmdb"

    @staticmethod
    def _search_source_name(entry) -> str:
        """Nombre del servicio que identificaría *entry* -- ComicVine para
        cómics, OpenLibrary (proveedor principal, con Google Books de apoyo
        automático -- ver core/book_identify.py) para ebooks de texto, TMDB
        para el resto (o si entry es None, p.ej. sin nada seleccionado
        todavía). Usado para que las etiquetas de "Buscar..." reflejen el
        servicio real en vez de decir siempre "TMDB" también para
        libros/cómics (ver _search_book_entry, que despacha a uno u otro
        según el tipo)."""
        if entry is None:
            return "TMDB"
        if entry.is_comic:
            return "ComicVine"
        if entry.is_book:
            return "OpenLibrary"
        return "TMDB"

    def _set_book_comic_type(self, entry, is_comic: bool):
        """Cambia a mano si *entry* se trata como libro de texto (OpenLibrary/
        Google Books) o cómic/manga (ComicVine) -- la extensión sola no basta
        para decidirlo (un .pdf/.epub/.cbz/.cbr puede ser cualquiera de los dos
        en la práctica, p.ej. un cómic escaneado en PDF), así que es una
        elección del usuario por archivo (ver menú contextual en
        _show_row_menu), no una detección automática. Por defecto
        (is_comic_file en core/renamer.py) .pdf/.epub/.mobi/.azw3 se tratan
        como libro y .cbz/.cbr como cómic -- esto solo anula esa
        clasificación por defecto para ESTE archivo.

        Recalcula entry.detected (is_comic cambia si detect_episode busca
        el patrón "#NN" del número de emisión, ver core/api_client.py) y
        limpia cualquier identificación previa -- viniera de OpenLibrary,
        Google Books o de ComicVine, ya no vale para el servicio nuevo --
        antes de relanzar la búsqueda con el servicio correcto."""
        if not entry.is_book or entry.is_comic == is_comic:
            return
        entry.is_comic = is_comic
        entry.detected = detect_episode(entry.name, is_book=entry.is_book, is_comic=entry.is_comic,
                                         folder_hint=Path(entry.path).parent.name)
        entry.media_info = None
        entry.new_name   = ""
        entry.status     = "pendiente"
        entry.confidence = 0
        entry.error_msg  = ""
        self._update_row(entry)
        if self._selected_entry is entry:
            self._reset_search_panel(entry)
            self._update_detail(entry)
        self._search_new_entries([entry])

    def _detail_meta_for(self, info: MediaInfo, vote_average: float = 0) -> str:
        """Línea de categoría del panel de detalle de Archivos -- tipo · año ·
        nota · géneros, mismas piezas que la línea "meta" del panel lateral
        de Recomendado. Los géneros se resuelven de genre_ids contra la caché
        de géneros TMDB (_genres_cache, cargada en Ajustes); si la caché
        todavía no está (p.ej. el usuario nunca abrió Ajustes) se muestra la
        línea sin géneros, no se bloquea nada esperando."""
        tipo = {"tv": "📺 Serie", "movie": "🎬 Película", "libro": "📚 Libro"}.get(
            info.media_type, "🎬 Película")
        meta = " · ".join(x for x in [
            tipo,
            info.year or "",
            f"⭐ {vote_average:.1f}" if vote_average else "",
        ] if x)
        genres = self._genre_names_for(info.media_type, info.genre_ids)
        if genres:
            meta = (meta + " · " if meta else "") + ", ".join(genres)
        return meta

    def _rename_selected(self):
        entry = self._selected_entry
        if not entry or not entry.new_name:
            self._set_status("Selecciona un archivo con nombre detectado", WARNING_COLOR)
            return
        if not self.config_data.get("rename_local", True):
            # Mismo criterio que _rename_worker -- no tocar el disco si
            # está desactivado en Ajustes, el nombre calculado se queda
            # listo igualmente para la subida.
            self._set_status(
                "Renombrado en origen desactivado en Ajustes -- se mantiene el nombre original en disco",
                WARNING_COLOR)
            return
        ok, msg = rename_file(entry.path, entry.new_name)
        if ok:
            entry.path   = msg
            entry.status = "renombrado"
            self._set_status(f"Renombrado: {entry.new_name}", SUCCESS_COLOR)
        else:
            entry.status    = "error"
            entry.error_msg = msg
            self._set_status(f"Error: {msg}", ERROR_COLOR)
        self._update_row(entry)

    def _provider_search(self, query: str, entry, override):
        """Búsqueda manual del panel de detalle: (tipo_de_resultados,
        resultados). *override* es el proveedor forzado con el selector
        ("tmdb"/"openlibrary"/"google_books"/"comicvine"/"mangadex"/"anilist"/
        "kitsu"); None o "auto" usa la cadena automática: cómics ->
        ComicVine; libros -> OpenLibrary con Google Books de respaldo; si
        no, TMDB. Llamar desde un hilo."""
        is_comic = bool(entry and entry.is_comic)
        is_book_only = bool(entry and entry.is_book and not entry.is_comic)
        if override is None or override == "auto":
            override = "comicvine" if is_comic else "openlibrary" if is_book_only else "tmdb"
        # Lista simple: TMDB/OpenLibrary/GoogleBooks/ComicVine/MangaDex/AniList/Kitsu
        if override == "tmdb":
            kind = "tmdb"
            results = self.tmdb.search_multi(query)
        elif override == "openlibrary":
            kind = "openlibrary"
            results = self.openlibrary_client.search_volumes(query)
        elif override == "google_books":
            kind = "book"
            results = self.book_client.search_volumes(query)
        elif override == "comicvine":
            kind = "comic"
            results = self.comicvine.search_volumes(query)
        elif override == "mangadex":
            kind = "mangadex"
            results = self.mangadex_client.search_volumes(query)
        elif override == "anilist":
            kind = "anilist"
            results = self.anilist_client.search_volumes(query)
        elif override == "kitsu":
            kind = "kitsu"
            results = self.kitsu_client.search_volumes(query)
        elif is_comic:
            kind = "comic"
            results = self.comicvine.search_volumes(query)
        elif is_book_only:
            # OpenLibrary primero (sin key, más fiable ahora mismo que
            # Google Books, ver core/book_identify.py) -- Google Books de
            # apoyo si no encuentra nada o falla.
            kind = "openlibrary"
            try:
                results = self.openlibrary_client.search_volumes(query)
            except Exception:
                results = []
            if not results:
                kind = "book"
                results = self.book_client.search_volumes(query)
        else:
            kind = "tmdb"
            results = self.tmdb.search_multi(query)
        return kind, results
