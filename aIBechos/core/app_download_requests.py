"""
Solicitudes de descarga de la web móvil (solicitudes-web/, ver
core/download_requests.py): el hilo que cada pocos minutos reclama las
pendientes, las lanza en aMule con el mismo embudo que el autocompletado,
comprueba si ya llegaron al servidor y avisa a la web.

Mixin sin interfaz que hereda QtAppCore (gui_qt/core_host.py) (usa lo de core/app_auto_complete.py y
core/app_files_core.py).
"""

import threading
import time as _time

from core.applog import get_logger
from core.ec_client import EcClient

_log = get_logger("aIBechos.gui", "app.log")

#: Caché corta del listado de archivos de las carpetas de películas del FTP,
#: para confirmar la presencia REAL de una peli antes de dar la solicitud por
#: hecha sin descargar (ver _movie_present_on_ftp). El ciclo del worker es de
#: minutos; ~2 min evita reconectar por cada peli de un lote sin arrastrar una
#: ficha fantasma de Jellyfin/Plex más de un ciclo.
_MOVIE_FTP_CACHE_TTL = 120.0
#: {"ts": float, "key": tuple, "listings": {root: [stems] | None}}
_movie_ftp_cache: dict = {"ts": 0.0, "key": None, "listings": None}
_movie_ftp_cache_lock = threading.Lock()


class DownloadRequestsMixin:
    # Constantes de clase (antes en App, gui/app.py)
    _DOWNLOAD_REQUESTS_STARTUP_DELAY = 120
    _DOWNLOAD_REQUESTS_EXPAND_CAP = 50
    #: Cada cuánto se publica el % de las descargas en marcha entre ciclos.
    #: Con 60 s, sumado a la caché de 20 s de la API y al refresco de la
    #: web, el % de la web iba hasta 2 min y pico por detrás de la app.
    _DOWNLOAD_REQUESTS_TICK = 30

    def _start_download_requests_worker(self):
        """Hilo daemon que atiende aIBechos_solicitudes.json: arranca con
        retardo tras abrir la app y repite cada download_requests_interval
        (defecto 5 min). Reclama pendientes (first-claim-wins con
        app_user_name), lanza las descargas en aMule con el mismo embudo
        que el autocompletado y marca done/failed. Entre ciclos completos,
        si hay descargas en marcha, un tick ligero publica solo el
        progreso (% descarga/subida) cada _DOWNLOAD_REQUESTS_TICK s para
        que la web lo enseñe casi en vivo. Ver _download_requests_cycle. Nunca lanza:
        cualquier fallo queda en app.log y el siguiente ciclo reintenta."""
        def _loop():
            _time.sleep(self._DOWNLOAD_REQUESTS_STARTUP_DELAY)
            next_full = 0.0
            while True:
                try:
                    interval = int(self.config_data.get("download_requests_interval", 300) or 300)
                except (TypeError, ValueError):
                    interval = 300
                now = _time.time()
                if now >= next_full:
                    try:
                        self._download_requests_cycle()
                    except Exception:
                        _log.exception("Solicitudes: fallo en el ciclo")
                    next_full = _time.time() + max(60, interval)
                else:
                    if bool(getattr(self, "_download_requests_hasty", False)):
                        try:
                            self._download_requests_progress_tick()
                        except Exception:
                            _log.debug("Solicitudes: fallo en el tick de progreso",
                                       exc_info=True)
                    _time.sleep(self._DOWNLOAD_REQUESTS_TICK)
        if self._download_requests_worker is None or not self._download_requests_worker.is_alive():
            self._download_requests_worker = threading.Thread(target=_loop, daemon=True)
            self._download_requests_worker.start()

    def _download_requests_user(self) -> str:
        """Quién reclama: app_user_name, o Equipo-<host> si está vacío
        (dos PCs sin nombre reclamarían igual y se pisarían el claim)."""
        user = (self.config_data.get("app_user_name", "") or "").strip()
        if user:
            return user
        try:
            import socket as _socket
            return f"Equipo-{_socket.gethostname()}"
        except Exception:
            return "Equipo"

    def _download_requests_remote_path(self) -> str:
        folder = (self.config_data.get("shared_data_ftp_path", "") or "").strip()
        if not folder:
            return ""
        from core.shared_data import filename
        return f"{folder.rstrip('/')}/{filename('solicitudes')}"

    def _download_requests_ftp(self):
        """Cliente FTP conectado según Ajustes, o None (sin red/credenciales).
        Quien lo recibe debe disconnect() en finally."""
        own_ftp = self._new_ftp_client()
        try:
            ok, _msg = own_ftp.connect(
                self.config_data.get("ftp_host", ""),
                int(self.config_data.get("ftp_port", 21)),
                self.config_data.get("ftp_user", ""),
                self.config_data.get("ftp_password", ""),
                self.config_data.get("ftp_use_tls", False))
        except Exception:
            return None
        if not ok:
            try:
                own_ftp.disconnect()
            except Exception:
                pass
            return None
        return own_ftp

    def _download_requests_push(self, data: dict, remote_path: str) -> bool:
        """Relee el remoto, fusiona *data* encima (gana lo más nuevo por
        solicitud, ver core/download_requests.merge) y sube. True si se
        guardó. Patrón anti-carrera de _toggle_favorite."""
        import json as _json
        from core import download_requests as _dr
        from core.shared_data import read_shared_json
        own_ftp = self._download_requests_ftp()
        if own_ftp is None:
            return False
        try:
            fresh, _is_new = read_shared_json(own_ftp, remote_path, "dict")
        except Exception:
            fresh = None
        try:
            if fresh is None:
                return False
            merged = _dr.prune(_dr.merge(data, fresh))
            payload = _json.dumps(merged, ensure_ascii=False).encode("utf-8")
            ok, _msg = own_ftp.upload_bytes(payload, remote_path)
            return bool(ok)
        except Exception:
            _log.exception("Solicitudes: fallo subiendo %s", remote_path)
            return False
        finally:
            try:
                own_ftp.disconnect()
            except Exception:
                pass

    def _download_requests_cycle(self):
        """Una pasada: done/stuck de mis activas, reclamar hasta el tope,
        lanzar descargas y subir cambios. Sin carpeta compartida o con el
        worker desactivado no hace nada."""
        from core import download_requests as _dr
        from core.shared_data import read_shared_json
        if not self.config_data.get("download_requests_enabled", True):
            return
        remote_path = self._download_requests_remote_path()
        if not remote_path:
            return
        user = self._download_requests_user()
        try:
            max_active = int(self.config_data.get("download_requests_max_active", 5) or 5)
        except (TypeError, ValueError):
            max_active = 5
        own_ftp = self._download_requests_ftp()
        if own_ftp is None:
            return
        try:
            data, _is_new = read_shared_json(own_ftp, remote_path, "dict")
        except Exception:
            data = None
        finally:
            try:
                own_ftp.disconnect()
            except Exception:
                pass
        if data is None:
            return
        # Cambios que no se pudieron subir en el ciclo anterior (fallo de
        # red al final): se fusionan primero para no perder claims. OJO: no
        # vaciar el carry aquí -- si ESTE ciclo tampoco consigue subir, se
        # perdería; se vacía solo tras un push con éxito (al final).
        carry = getattr(self, "_download_requests_carry", None) or {}
        if carry:
            data = _dr.merge(data, carry)
        data = _dr.prune(data)
        # Para el ⚡ (core/app_auto_complete.py::_auto_requested_episodes):
        # qué capítulos tienen ya solicitud en curso.
        self._download_requests_last_data = (_time.time(), data)
        # La web, en esa misma pasada horaria, pasa a la cola las
        # presolicitadas que ya se pueden conseguir Y pide los capítulos
        # de las series seguidas (⚡ Seguir serie, sol_follow_run): se le
        # avisa siempre, no solo con presolicitadas (con su tope de 30 min).
        self._download_requests_waiting_check_web()
        my_ids = [rid for rid, e in data.items()
                  if isinstance(e, dict) and e.get("claimed_by") == user
                  and e.get("status") in ("claimed", "downloading")]
        # Si se trae carry (cambios sin subir del ciclo anterior), hay que
        # intentar publicarlo aunque esta pasada no cambie nada más.
        changed = bool(carry)
        # Canceladas desde la web que tenía este PC: fuera de aMule.
        for rid in _dr.to_cancel(data, user):
            if self._download_request_cancel_amule(data.get(rid) or {}, data):
                nd = _dr.mark_cancel_done(data, rid)
                if nd is not None:
                    data = nd
                    changed = True
                    _log.info("Solicitudes: %s cancelada desde la web, descarga quitada de aMule",
                              _dr.describe(data.get(rid) or {}))
        # Índice directo del servidor para las que no tienen fila en
        # memoria/caché (una sola ronda de listados por ciclo).
        wanted = {}
        recheck_ids = _dr.failed_to_recheck(data, user)
        for rid in my_ids + recheck_ids:
            entry = data.get(rid) or {}
            if _dr.is_replacement(entry):
                continue  # ya estaba: la presencia no dice nada (ver check_done)
            try:
                tid = int(entry.get("tmdb_id"))
            except (TypeError, ValueError):
                continue
            wanted[tid] = {"media_type": entry.get("media_type"),
                           "title": entry.get("title"),
                           "year": entry.get("year")}
        try:
            server_index = self._download_requests_server_index(wanted)
            server_index_ok = True
        except Exception:
            server_index = {}
            server_index_ok = False
        done_now = 0
        failed_now = 0
        amule_queue, local_names = self._download_requests_amule_state(
            any((data.get(r) or {}).get("status") == "downloading" for r in my_ids))
        try:
            from core import upload_progress as _up
            _uploading_now = set(_up.snapshot())
        except Exception:
            _uploading_now = set()
        for rid in my_ids:
            entry_r = data.get(rid) or {}
            # Solo el PC reclamante evalúa el done de sus solicitudes, y
            # comparte proceso con su AutoWatcher: si el registro local
            # dice que se está subiendo ahora mismo, el parcial en el
            # servidor puede parecer "ya está" (indexado a medias) y no
            # se da done en este ciclo. (El up_percent conservado en la
            # entrada NO vale como guarda: tras terminar la subida sin
            # dato en vivo se quedaría para siempre y bloquearía el done.)
            if (entry_r.get("status") == "downloading"
                    and self._download_request_up_key(entry_r) in _uploading_now):
                continue
            outcome = self._download_request_check_done(data.get(rid) or {}, server_index)
            if outcome is None and amule_queue is not None:
                # Perdida solo si falta en varias lecturas SEGUIDAS de la
                # cola: una lectura a medias (aMule cargado) no debe
                # gastar un intento (ver _dr.LOST_CONFIRM_READS).
                if _dr.lost_in_amule(data.get(rid) or {}, amule_queue, local_names):
                    misses = self._download_requests_lost_misses.get(rid, 0) + 1
                    self._download_requests_lost_misses[rid] = misses
                    if misses >= _dr.LOST_CONFIRM_READS:
                        outcome = "lost"
                        self._download_requests_lost_misses.pop(rid, None)
                    else:
                        _log.debug("Solicitudes: %s no aparece en aMule (%d/%d)",
                                   rid, misses, _dr.LOST_CONFIRM_READS)
                else:
                    self._download_requests_lost_misses.pop(rid, None)
            if outcome is None and amule_queue is not None:
                # Sigue en MI aMule (o terminada esperando subida): latido
                # para que otro equipo no la reclame y la baje otra vez
                # (ver can_take_over). Sin cola leída no se late: si este
                # PC no ve su aMule, que pueda cogerla otro.
                nd = _dr.touch_heartbeat(data, rid, user)
                if nd is not None:
                    data = nd
                    changed = True
            if outcome == "done":
                nd = _dr.mark_status(data, rid, "done", user=user)
                if nd is not None:
                    data = nd
                    changed = True
                    done_now += 1
                    _log.info("Solicitudes: %s completada (%s)", rid, _dr.describe(data.get(rid) or {}))
                    # Ya está en el servidor (a menudo por otra vía: subida
                    # manual): quitar su descarga de aMule para que no siga
                    # bajando días algo redundante y confunda (caso real:
                    # Andrómeda, completando en aMule lo ya subido). Sin
                    # reintentos aquí: el barrido horario reintenta.
                    try:
                        self._download_request_cancel_amule(data.get(rid) or {}, data)
                    except Exception:
                        pass
            elif outcome == "lost":
                _why = ("aMule ya lo había descargado, pero el archivo no está en la carpeta vigilada"
                        if (data.get(rid) or {}).get("amule_completed")
                        else "descarga incompleta")
                nd = _dr.release(data, rid, user=user, error=_why)
                if nd is not None:
                    data = nd
                    changed = True
                    if (nd.get(rid) or {}).get("status") == "failed":
                        failed_now += 1
                    _log.info("Solicitudes: %s descarga incompleta, se vuelve a lanzar",
                              _dr.describe(data.get(rid) or {}))
            elif outcome == "relaunch":
                nd = _dr.mark_status(data, rid, "claimed", user=user)
                if nd is not None:
                    data = nd
                    changed = True
            elif outcome == "stuck":
                nd = _dr.release(data, rid, user=user, error="sin verificar en 7 días")
                if nd is not None:
                    data = nd
                    changed = True
                    if (nd.get(rid) or {}).get("status") == "failed":
                        failed_now += 1
        # Fallidas recientes que al final llegaron al servidor (subida
        # tardía, a mano o por otro equipo): "Lista" en la web, no
        # "Fallida". recheck_ids ya no son solo las de este PC (ver
        # failed_to_recheck): cualquier equipo al día puede cerrar una
        # fallida cuyo contenido ya esté subido, aunque la reclamara otro
        # que sigue apagado o en versión vieja. Por eso el done va con
        # user="" (sin control de dueño): solo se llega aquí con la
        # presencia CONFIRMADA en el servidor, nunca se relanza nada.
        for rid in recheck_ids:
            try:
                outcome = self._download_request_check_done(data.get(rid) or {}, server_index)
            except Exception:
                outcome = None
            if outcome != "done":
                continue
            nd = _dr.mark_status(data, rid, "done", user="")
            if nd is not None:
                data = nd
                changed = True
                done_now += 1
                _log.info("Solicitudes: %s estaba fallida pero ya está en el servidor, completada",
                          _dr.describe(data.get(rid) or {}))
        # Las fallidas que no aparecieron (ya mirado justo arriba) vuelven
        # a la cola pasados unos días, un número limitado de veces. Sin
        # índice del servidor no se sabe si ya están: se espera a otro ciclo.
        _revived = []
        if server_index_ok:
            data, _revived = _dr.revive_failed(data, user)
        for rid in _revived:
            changed = True
            _log.info("Solicitudes: %s estaba fallida, se vuelve a intentar (%d/%d)",
                      _dr.describe(data.get(rid) or {}),
                      int((data.get(rid) or {}).get("revivals") or 0), _dr.FAILED_MAX_REVIVALS)
        # Solo ocupan hueco las recientes: una descarga de más de
        # CLAIM_TTL_SECONDS sigue en aMule esperando fuentes (el done
        # llega al subirse) y contarla bloqueaba la cola entera -- caso
        # real: 5 capítulos sin fuentes desde la mañana y nada nuevo se
        # lanzaba en horas.
        active = sum(1 for _rid, e in data.items()
                     if isinstance(e, dict) and e.get("claimed_by") == user
                     and e.get("status") in ("claimed", "downloading")
                     and not _dr.is_claim_stale(e))
        claimed_now = []
        candidates = _dr.pending_for_worker(data) if active < max(1, max_active) else []
        if candidates and not self._download_requests_amule_reachable():
            # Sin aMule no se reclama nada: lo cogería este PC para
            # soltarlo luego con intento gastado, y la web acababa en
            # "Fallida" algo que ningún equipo había buscado.
            _log.info("Solicitudes: aMule no responde en este equipo, no se reclaman "
                      "%d pendiente(s)", len(candidates))
            self._download_requests_warn_amule_down(len(candidates))
            candidates = []
        if candidates:
            # datos2 por debajo del mínimo: no se descarga nada. No se
            # reclama (si no, se reclamaría y soltaría en cada ciclo); lo
            # ya reclamado por este equipo se suelta más abajo sin gastar
            # intento (ver LOW_SPACE_REASON en _download_request_launch).
            try:
                from core.amule_download import download_space_ok
                space_ok, _free, _minb = download_space_ok(self.config_data)
            except Exception:
                space_ok = True
            if not space_ok:
                _log.info("Solicitudes: datos2 por debajo del mínimo, no se reclaman "
                          "%d pendiente(s) hasta liberar espacio", len(candidates))
                candidates = []
        for rid, _entry in candidates:
            if active >= max(1, max_active):
                break
            if (_entry.get("claimed_by") == user
                    and _entry.get("status") == "downloading"):
                # Ya está en MI aMule: relanzarla repetiría la búsqueda y
                # podría bajar otra copia. Otro equipo sí puede cogerla.
                continue
            nd = _dr.claim(data, rid, user)
            if nd is None:
                continue
            data = nd
            active += 1
            changed = True
            claimed_now.append(rid)
        if claimed_now:
            # Publicar los claims ANTES de lanzar (búsquedas de minutos):
            # así otro PC los ve reclamados y no duplica el trabajo.
            if self._download_requests_push(data, remote_path):
                changed = False
            else:
                self._download_requests_carry = _dr.merge(
                    getattr(self, "_download_requests_carry", None) or {}, data)
        # Lo recién reclamado no ha pasado por check_done (eso solo mira
        # my_ids, de antes de reclamar): sin esto se lanzaba en aMule algo
        # que ya estaba en el servidor y días después llegaba como
        # "Omitido: ya existe en el servidor" (real: La Odisea pedida el
        # 20/11 con la peli subida el 17; Beastars 1x12, Pequeños
        # profetas 1x04).
        if claimed_now:
            try:
                data, _pre_done = self._download_requests_done_before_launch(
                    data, claimed_now, user)
            except Exception:
                _log.debug("Solicitudes: no se pudo comprobar lo reclamado antes de lanzar",
                           exc_info=True)
                _pre_done = []
            if _pre_done:
                changed = True
                done_now += len(_pre_done)
                claimed_now = [r for r in claimed_now if r not in _pre_done]
        amule_down = False
        for rid in list(claimed_now) + [rid for rid in my_ids
                                        if isinstance(data.get(rid), dict)
                                        and data.get(rid).get("status") == "claimed"]:
            entry = data.get(rid) or {}
            if entry.get("claimed_by") != user or entry.get("status") != "claimed":
                continue
            if amule_down:
                # aMule se cayó a mitad de ciclo: el resto se suelta sin
                # buscar (y sin gastar intento) para que lo coja otro.
                nd = _dr.unclaim(data, rid, user=user, error=_dr.AMULE_UNAVAILABLE)
                if nd is not None:
                    data = nd
                    changed = True
                continue
            nd, _launched = self._download_request_launch(data, rid)
            if (nd is not None and not _launched
                    and (nd.get(rid) or {}).get("status") == "pending"
                    and (nd.get(rid) or {}).get("last_error") == _dr.AMULE_UNAVAILABLE):
                amule_down = True
            if nd is not None:
                data = nd
                changed = True
                if (nd.get(rid) or {}).get("status") == "failed":
                    # Sin candidato tras agotar los intentos: se avisa.
                    failed_now += 1
                if _launched:
                    # Hay descarga nueva en marcha: ticks rápidos ya.
                    self._download_requests_hasty = True
        # my_ids es de antes de reclamar/lanzar: recalcular para que lo
        # recién lanzado publique su progreso desde este mismo ciclo.
        my_ids = [rid for rid, e in data.items()
                  if isinstance(e, dict) and e.get("claimed_by") == user
                  and e.get("status") in ("claimed", "downloading")]
        # Progreso para la web (buscando→% descarga→% subida): con la
        # cola de aMule ya leída y las subidas en curso. Barato y con
        # detección de cambios (solo sube si algo se movió).
        try:
            data, _prog = self._download_requests_publish_progress(
                data, my_ids, amule_queue or [])
            changed = changed or _prog
        except Exception:
            _log.debug("Solicitudes: no se pudo publicar el progreso", exc_info=True)
        # Huérfanas en aMule de solicitudes ya finales (ver método).
        try:
            self._download_requests_sweep_finished(data, amule_queue)
        except Exception:
            pass
        if changed:
            if self._download_requests_push(data, remote_path):
                self._download_requests_carry = {}
                if done_now or failed_now:
                    self._download_requests_notify_web()
            else:
                self._download_requests_carry = _dr.merge(
                    getattr(self, "_download_requests_carry", None) or {}, data)

    def _download_requests_done_before_launch(self, data: dict, rids: list, user: str):
        """Marca "done" (sin lanzar nada en aMule) las solicitudes de *rids*
        que ya están en el servidor. Devuelve (data, ids_completadas).
        Las sustituciones no cuentan: ya estaba, y se pide otra copia."""
        from core import download_requests as _dr
        wanted = {}
        for rid in rids:
            entry = data.get(rid) or {}
            if _dr.is_replacement(entry):
                continue
            try:
                tid = int(entry.get("tmdb_id"))
            except (TypeError, ValueError):
                continue
            wanted[tid] = {"media_type": entry.get("media_type"),
                           "title": entry.get("title"),
                           "year": entry.get("year")}
        if not wanted:
            return data, []
        try:
            server_index = self._download_requests_server_index(wanted)
        except Exception:
            server_index = {}
        done = []
        for rid in rids:
            entry = data.get(rid) or {}
            if _dr.is_replacement(entry):
                continue
            if self._download_request_check_done(entry, server_index) != "done":
                continue
            nd = _dr.mark_status(data, rid, "done", user=user)
            if nd is None:
                continue
            data = nd
            done.append(rid)
            _log.info("Solicitudes: %s ya está en el servidor, completada sin descargar",
                      _dr.describe(data.get(rid) or {}))
        return data, done

    def _download_request_cancel_amule(self, entry: dict, data: dict | None = None) -> bool:
        """Quita de aMule la descarga de una solicitud cancelada desde la
        web (borra también lo descargado a medias). True si ya no queda
        nada suyo en aMule; False si aMule no responde (se reintenta en
        el siguiente ciclo). Con *data* (la cola), respeta las descargas
        de las solicitudes en curso (ver _dr.active_amule_hashes)."""
        from core import download_requests as _dr
        try:
            with self._amule_ec_lock:
                ec = EcClient(host=self.config_data.get("amule_host", "localhost"),
                              port=self.config_data.get("amule_port", 4712),
                              password=self.config_data.get("amule_password", ""),
                              timeout=8.0)
                ec.connect()
                try:
                    queue = [{"hash_hex": it.get("hash_hex"), "name": it.get("name")}
                             for it in (ec.get_download_queue() or [])]
                    keep = _dr.active_amule_hashes(data) if data else ()
                    for h in _dr.amule_hashes_to_cancel(entry, queue, keep):
                        ok, msg = ec.cancel_download(h)
                        if not ok:
                            _log.warning("Solicitudes: no se pudo cancelar %s en aMule: %s", h, msg)
                            return False
                finally:
                    ec.close()
        except Exception as e:
            _log.debug("Solicitudes: aMule no disponible para cancelar (%s)", e)
            return False
        return True

    def _web_request_search_query(self, entry: dict) -> tuple:
        """(query, expected_year, is_movie) para buscar A MANO en Descargas
        lo pedido por una solicitud: la misma query del primer objetivo que
        usaría el lanzamiento automático. Hace red (TMDB canónico): llamar
        desde un worker, nunca desde la interfaz."""
        from core.amule_search import build_amule_query, build_amule_season_query
        name, year = self._download_request_canonical(entry)
        if not name:
            # Fila de tabla (trae "name", no "title"): vale igual.
            name = str(entry.get("name") or "").strip()
            year = str(entry.get("year") or "").strip()
        if not name:
            return "", None, entry.get("media_type") == "movie"
        is_movie = entry.get("media_type") == "movie"
        try:
            templates = self.config_data.get("series_search_patterns", {}) or {}
        except Exception:
            templates = {}
        try:
            prefers = bool(self._series_prefers_castellano(name))
        except Exception:
            prefers = False
        try:
            targets = self._download_request_targets(entry, name)
        except Exception:
            targets = []
        target = targets[0] if targets else ("movie",)
        try:
            year_int = int(year) if str(year).isdigit() else None
        except (TypeError, ValueError):
            year_int = None
        if target[0] == "season_pack":
            query = build_amule_season_query(name, target[1], templates, prefers)
        elif target[0] == "episode":
            _t, s, e = target
            query = build_amule_query(name, s, e, year, templates, prefers)
        else:
            query = build_amule_query(name, None, None, year, templates, prefers)
        return query, year_int if is_movie else None, is_movie

    def _download_now_request(self, req_id: str) -> str:
        """Descarga automática INMEDIATA de una solicitud (botón ⬇): reclama
        (o resetea si estaba fallida) y lanza en ESTE hilo -- llamar desde un
        worker, tarda minutos. No respeta el tope de simultáneas: es una
        orden manual. Devuelve el mensaje para la barra de estado."""
        from core import download_requests as _dr
        user = self._download_requests_user()
        remote_path = self._download_requests_remote_path()
        if not req_id or not remote_path:
            return "Sin carpeta compartida"
        from core.shared_data import read_shared_json
        own_ftp = self._download_requests_ftp()
        if own_ftp is None:
            return "No se pudo conectar con el servidor"
        try:
            data, _is_new = read_shared_json(own_ftp, remote_path, "dict")
        except Exception:
            data = None
        finally:
            try:
                own_ftp.disconnect()
            except Exception:
                pass
        if not isinstance(data, dict):
            return "No se pudo leer la cola"
        entry = data.get(req_id)
        if not isinstance(entry, dict):
            return "La solicitud ya no existe"
        status = entry.get("status")
        if status not in _dr.LAUNCHABLE_STATUSES:
            return "Ya está en marcha o terminada"
        if status == "cancelled":
            # Si este PC aún no quitó de aMule la descarga cancelada, se
            # quita ya: si no, el ciclo siguiente la quitaría por hash...
            # y podría ser el mismo archivo que se va a lanzar ahora.
            if entry.get("claimed_by") == user and not entry.get("cancel_done"):
                if not self._download_request_cancel_amule(entry, data):
                    return "aMule no responde: inténtalo en un momento"
                data = _dr.mark_cancel_done(data, req_id) or data
            relaunched = _dr.relaunch_cancelled(data, req_id)
            if relaunched is None:
                return "No se pudo repetir la solicitud"
            req_id, data = relaunched
        elif status in ("failed", "waiting"):
            # Presolicitada: "Descargar ahora mismo" no espera a que la web
            # la dé por disponible.
            entry = {**entry, "status": "pending", "claimed_by": "", "claimed_at": 0,
                     "attempts": 0, "last_error": ""}
            data = dict(data)
            data[req_id] = entry
        nd = _dr.claim(data, req_id, user)
        if nd is None:
            return "Ya la tiene otro equipo en marcha"
        data = nd
        if not self._download_requests_push(data, remote_path):
            return "No se pudo publicar el claim"
        nd2, launched = self._download_request_launch(data, req_id)
        if nd2 is not None:
            data = nd2
            self._download_requests_push(data, remote_path)
        if launched:
            return f"Lanzada: {_dr.describe(data.get(req_id) or {})}"
        err = str(((data.get(req_id) or {}).get("last_error")) or "no encontrado")
        return f"No se pudo lanzar: {err}"

    def _cancel_web_request(self, req_id: str) -> bool:
        """Cancela una solicitud de la web desde este equipo (botón de la
        subpestaña Solicitudes): la marca "cancelled" en la cola compartida
        (pegajoso en merge, ver core/download_requests.py) y quita su
        descarga de aMule si la tenía este PC. El worker en curso la ignora
        desde entonces por estado final. True si quedó cancelada."""
        from core import download_requests as _dr
        user = self._download_requests_user()
        remote_path = self._download_requests_remote_path()
        if not req_id or not remote_path:
            return False
        entry = None
        try:
            from core.shared_data import read_shared_json
            own_ftp = self._download_requests_ftp()
            if own_ftp is None:
                return False
            try:
                data, _is_new = read_shared_json(own_ftp, remote_path, "dict")
            finally:
                try:
                    own_ftp.disconnect()
                except Exception:
                    pass
            if not isinstance(data, dict):
                return False
            entry = data.get(req_id)
            if not isinstance(entry, dict) or entry.get("status") not in _dr.ACTIVE_STATUSES:
                return False
            nd = _dr.mark_status(data, req_id, "cancelled", user=user)
            if nd is None:
                return False   # reclamada por otro equipo: no tocar
            cancelled = dict(nd.get(req_id) or {})
            cancelled["cancelled_by"] = user
            nd = dict(nd)
            nd[req_id] = cancelled
            if not self._download_requests_push(nd, remote_path):
                return False
        except Exception:
            _log.exception("Solicitudes: no se pudo cancelar %s", req_id)
            return False
        try:
            if isinstance(entry, dict):
                self._download_request_cancel_amule(entry, nd)
        except Exception:
            pass
        _log.info("Solicitudes: %s cancelada por %s", _dr.describe(entry), user)
        return True

    def _download_request_for_amule(self, hash_hex: str, name: str = "") -> tuple:
        """(req_id, descripción) de MI solicitud en curso (claimed o
        downloading reclamada por este equipo) cuya descarga de aMule es
        *hash_hex* (o se llama *name* si no guarda hashes), o ("", "") si
        no hay. Para que "Cancelar descarga" de Descargas cancele también
        la solicitud web: si no, queda en "Descargando 67%" y el worker la
        relanza (real: Animales 2026). Solo las mías: la reclamada por otro
        equipo no se toca. Lee la cola compartida; ("", "") sin red.
        Llamar desde un worker, nunca desde la interfaz. Nunca lanza."""
        from core import download_requests as _dr
        try:
            user = self._download_requests_user()
            remote_path = self._download_requests_remote_path()
            if not remote_path:
                return "", ""
            own_ftp = self._download_requests_ftp()
            if own_ftp is None:
                return "", ""
            try:
                from core.shared_data import read_shared_json
                data, _is_new = read_shared_json(own_ftp, remote_path, "dict")
            finally:
                try:
                    own_ftp.disconnect()
                except Exception:
                    pass
            if not isinstance(data, dict):
                return "", ""
            hh = str(hash_hex or "").strip().lower()
            nm = str(name or "")
            for rid, entry in data.items():
                if not isinstance(entry, dict):
                    continue
                if entry.get("status") not in ("claimed", "downloading"):
                    continue
                if (entry.get("claimed_by") or "") != user:
                    continue
                hashes = {str(h).lower() for h in (entry.get("amule_hashes") or [])}
                if hh and hashes and hh in hashes:
                    return str(rid), _dr.describe(entry)
                if nm and not hashes and _dr._name_is_request(entry, nm):
                    return str(rid), _dr.describe(entry)
            return "", ""
        except Exception:
            return "", ""

    #: Cada cuánto se repite el aviso de "aMule cerrado con solicitudes".
    _AMULE_WARN_EVERY = 6 * 3600

    def _download_requests_warn_amule_down(self, n: int) -> None:
        """Aviso de escritorio (como mucho cada _AMULE_WARN_EVERY): hay
        solicitudes esperando y el aMule de este equipo no responde.
        Antes no se enteraba nadie (real: un PC con aMule cerrado varios
        días mientras las solicitudes se quedaban sin bajar). Nunca lanza."""
        try:
            now = _time.time()
            if now - float(getattr(self, "_download_requests_amule_warn_ts", 0) or 0)                     < self._AMULE_WARN_EVERY:
                return
            self._download_requests_amule_warn_ts = now
            self._send_notification(
                "aMule está cerrado",
                f"Hay {n} solicitud{'es' if n != 1 else ''} esperando. "
                "Abre aMule para que este equipo pueda descargarlas.")
        except Exception:
            pass

    def _download_requests_amule_reachable(self) -> bool:
        """¿Responde el aMule de este equipo (EC)? Antes de reclamar: un PC
        con aMule cerrado, sin EC o con eMule reclamaba y gastaba los
        intentos de todo lo pendiente. Si el lock de EC está cogido es que
        algo está hablando con aMule ahora mismo: responde. Nunca lanza."""
        lock = getattr(self, "_amule_ec_lock", None)
        got = False
        try:
            if lock is not None:
                got = lock.acquire(timeout=1.0)
                if not got:
                    return True
            ec = EcClient(host=self.config_data.get("amule_host", "localhost"),
                          port=self.config_data.get("amule_port", 4712),
                          password=self.config_data.get("amule_password", ""),
                          timeout=5.0)
            try:
                ec.connect()
                return True
            finally:
                try:
                    ec.close()
                except Exception:
                    pass
        except Exception as e:
            _log.debug("Solicitudes: aMule no responde (%s)", e)
            return False
        finally:
            if got:
                try:
                    lock.release()
                except Exception:
                    pass

    def _download_requests_amule_state(self, needed: bool):
        """(cola de aMule [{hash_hex, name}] o None si no se pudo leer,
        nombres de archivo de la carpeta vigilada) -- para detectar
        descargas de solicitudes que ya no están en aMule (ver
        _dr.lost_in_amule). Sin aMule: (None, []) y no se toca nada."""
        if not needed:
            return None, []
        queue = None
        try:
            with self._amule_ec_lock:
                ec = EcClient(host=self.config_data.get("amule_host", "localhost"),
                              port=self.config_data.get("amule_port", 4712),
                              password=self.config_data.get("amule_password", ""),
                              timeout=8.0)
                ec.connect()
                try:
                    # Con % y velocidad: además de detectar descargas
                    # perdidas, se publica el progreso en la cola
                    # compartida para que la web lo enseñe.
                    queue = [{"hash_hex": it.get("hash_hex"), "name": it.get("name"),
                              "percent": it.get("percent"), "speed": it.get("speed")}
                             for it in (ec.get_download_queue(strict=True) or [])]
                finally:
                    ec.close()
        except Exception as e:
            _log.debug("Solicitudes: sin cola de aMule (%s)", e)
            return None, []
        names = []
        folder = (self.config_data.get("watch_folder", "") or "").strip()
        if folder:
            try:
                import os as _os
                for _root, _dirs, files in _os.walk(folder):
                    names.extend(files)
                    if len(names) > 5000:
                        break
            except Exception:
                pass
        return queue, names

    @staticmethod
    def _download_request_dl_match(entry: dict, queue: list) -> tuple:
        """(percent, speed) de la descarga de *entry* en la cola de aMule,
        o (None, 0) si no está. Por hashes si los hay, por nombre si no
        (misma regla que lost_in_amule). Nunca lanza."""
        try:
            hashes = {str(h).lower() for h in (entry.get("amule_hashes") or [])}
            hits = []
            for it in queue or []:
                if not isinstance(it, dict):
                    continue
                if hashes:
                    if str(it.get("hash_hex") or "").lower() in hashes:
                        hits.append(it)
                else:
                    from core import download_requests as _dr
                    if _dr._name_is_request(entry, str(it.get("name") or "")):
                        hits.append(it)
            if not hits:
                return None, 0
            pcts = []
            speed = 0
            for it in hits:
                try:
                    p = float(it.get("percent"))
                except (TypeError, ValueError):
                    continue
                pcts.append(max(0.0, min(100.0, p)))
                try:
                    speed += max(0, int(it.get("speed") or 0))
                except (TypeError, ValueError):
                    pass
            if not pcts:
                return None, speed
            return sum(pcts) / len(pcts), speed
        except Exception:
            return None, 0

    @staticmethod
    def _download_request_up_key(entry: dict):
        """Clave para core/upload_progress de lo pedido, o None."""
        try:
            mt = str(entry.get("media_type") or "").strip().lower()
            if mt not in ("tv", "movie"):
                return None
            tid = int(entry.get("tmdb_id"))
            if tid <= 0:
                return None
            s = entry.get("season")
            e = entry.get("episode")
            s = int(s) if s is not None else None
            e = int(e) if e is not None else None
            if mt == "movie":
                s, e = None, None
            return (mt, tid, s, e)
        except (TypeError, ValueError):
            return None

    def _download_requests_publish_progress(self, data: dict, my_ids: list,
                                            amule_queue) -> tuple:
        """Escribe dl_percent/dl_speed/up_percent de mis "downloading"
        según la cola de aMule y las subidas en curso. Devuelve
        (nuevo_data, cambió_algo). La subida en curso manda sobre la
        descarga (es la fase posterior). Sin dato se limpia (la web
        enseña indeterminado). Nunca lanza."""
        from core import download_requests as _dr
        try:
            from core import upload_progress as _up
            registry = _up.snapshot()
        except Exception:
            registry = {}
        changed = False
        for rid in my_ids:
            entry = data.get(rid) if isinstance(data, dict) else None
            if not isinstance(entry, dict) or entry.get("status") != "downloading":
                continue
            key = self._download_request_up_key(entry)
            up = registry.get(key) if key is not None else None
            if up is not None:
                try:
                    up_pct = int(round(max(0.0, min(1.0, float(up))) * 100))
                except (TypeError, ValueError):
                    up_pct = None
            else:
                up_pct = None
            if up_pct is not None:
                nd = _dr.set_progress(data, rid, up_percent=up_pct)
            else:
                dl_pct, speed = self._download_request_dl_match(entry, amule_queue or [])
                if dl_pct is not None:
                    nd = _dr.set_progress(data, rid, dl_percent=dl_pct,
                                          dl_speed=speed, up_percent=None)
                else:
                    # Sin dato en vivo (aMule parado, entre descarga y
                    # subida): se conserva el último % publicado en vez
                    # de limpiarlo.
                    continue
            if nd is not None:
                data = nd
                changed = True
        self._download_requests_hasty = any(
            isinstance((data.get(rid) if isinstance(data, dict) else None), dict)
            and (data.get(rid) or {}).get("status") == "downloading"
            for rid in my_ids)
        return data, changed

    def _download_requests_progress_tick(self) -> bool:
        """Tick ligero entre ciclos completos: relee la cola compartida,
        repinta solo el progreso de mis descargas y lo sube si cambió.
        True si publicó algo. Nunca lanza: los fallos se ignoran (el
        ciclo completo reintenta)."""
        from core import download_requests as _dr
        from core.shared_data import read_shared_json
        try:
            user = self._download_requests_user()
            remote_path = self._download_requests_remote_path()
            if not remote_path:
                return False
            own_ftp = self._download_requests_ftp()
            if own_ftp is None:
                return False
            try:
                data, _is_new = read_shared_json(own_ftp, remote_path, "dict")
            finally:
                try:
                    own_ftp.disconnect()
                except Exception:
                    pass
            if not isinstance(data, dict):
                return False
            my_ids = [rid for rid, e in data.items()
                      if isinstance(e, dict) and e.get("claimed_by") == user
                      and e.get("status") == "downloading"]
            if not my_ids:
                self._download_requests_hasty = False
                return False
            amule_queue = None
            try:
                amule_queue, _names = self._download_requests_amule_state(True)
            except Exception:
                amule_queue = None
            data, changed = self._download_requests_publish_progress(
                data, my_ids, amule_queue or [])
            if changed:
                return bool(self._download_requests_push(data, remote_path))
            return False
        except Exception:
            return False

    def _download_requests_sweep_finished(self, data: dict, amule_queue) -> None:
        """Barrido: quita de aMule las descargas lanzadas para solicitudes
        que ya están terminadas (done/cancelled) — llegaron al
        servidor por otra vía y su descarga siguió en aMule hasta
        terminar días después (caso real: Andrómeda). Solo por hash
        exacto guardado en la solicitud (nunca por nombre: no se toca
        nada del usuario). Una vez por hora como mucho; si no hay cola
        leída y toca, la lee. Nunca lanza."""
        from core import download_requests as _dr
        try:
            now = _time.time()
            if now - float(self._download_requests_sweep_ts or 0) < 3600:
                return
            queue = amule_queue
            if queue is None:
                try:
                    queue, _names = self._download_requests_amule_state(True)
                except Exception:
                    queue = None
            queued = {str(it.get("hash_hex") or "").lower()
                      for it in (queue or []) if isinstance(it, dict)}
            queued.discard("")
            if not queued:
                return
            self._download_requests_sweep_ts = now
            targets = set()
            for entry in (data or {}).values():
                if not isinstance(entry, dict):
                    continue
                # "failed" NO: que falle en otro equipo no dice nada de la
                # copia que baja aquí, y si termina, el recheck de fallidas
                # la pasa a "Lista" (real: Andrómeda 2x09-3x10, 24
                # capítulos bajando en este aMule; otro PC se las quedó,
                # fallaron allí y este barrido borró las buenas de aquí).
                if entry.get("status") not in ("done", "cancelled"):
                    continue
                for h in (entry.get("amule_hashes") or []):
                    h = str(h).lower()
                    if h in queued:
                        targets.add(h)
            # Ni lo que es de una solicitud en curso (la misma pedida otra
            # vez suele bajar el MISMO archivo, ver active_amule_hashes).
            targets -= _dr.active_amule_hashes(data)
            if not targets:
                return
            with self._amule_ec_lock:
                ec = EcClient(host=self.config_data.get("amule_host", "localhost"),
                              port=self.config_data.get("amule_port", 4712),
                              password=self.config_data.get("amule_password", ""),
                              timeout=8.0)
                ec.connect()
                try:
                    for h in sorted(targets):
                        try:
                            ec.cancel_download(h)
                        except Exception:
                            pass
                finally:
                    ec.close()
            _log.info("Solicitudes: quitadas de aMule %d descarga(s) de solicitudes ya finales",
                      len(targets))
        except Exception:
            pass

    def _download_requests_notify_web(self):
        """Avisa a la web de solicitudes de que hay novedades (algo
        completado o fallido, ya escrito en la cola compartida): la web
        relee la cola y manda la notificación push a quien lo pidió (ver
        api/index.php notify_check). En un hilo y sin reintentos: si
        falla, la web lo detecta igual al usarse. Nunca lanza."""
        self._download_requests_ping_web("notify_check")

    #: Cada cuánto, como mucho, se pide a la web que revise las
    #: presolicitadas (ella además se limita a una vez por hora).
    _WAITING_CHECK_EVERY = 30 * 60

    def _download_requests_waiting_check_web(self):
        """Pide a la web que mire si alguna presolicitada ("waiting") ya
        se puede conseguir y la pase a "pending" (api/index.php
        waiting_check: la disponibilidad -- plataformas, cines, doblaje --
        solo la sabe calcular la web). Así entran en la cola aunque nadie
        abra la web. Como mucho cada _WAITING_CHECK_EVERY."""
        now = _time.time()
        if now - self._download_requests_waiting_ts < self._WAITING_CHECK_EVERY:
            return
        self._download_requests_waiting_ts = now
        self._download_requests_ping_web("waiting_check")

    def _download_requests_ping_web(self, action: str):
        """GET a api/index.php?action=*action* de la web de solicitudes
        (sin sesión), en un hilo y sin reintentos. Nunca lanza."""
        base = (self.config_data.get("solicitudes_web_url", "") or "").strip()
        if not base:
            return

        def _go():
            import urllib.request
            url = base.rstrip("/") + "/api/index.php?action=" + action
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "aIBechos"})
                with urllib.request.urlopen(req, timeout=60) as resp:
                    _log.info("Solicitudes: %s en la web (%s): %s", action, resp.status,
                              resp.read(200).decode("utf-8", "replace"))
            except Exception as e:
                _log.warning("Solicitudes: no se pudo llamar a la web (%s): %s", url, e)
        threading.Thread(target=_go, daemon=True).start()

    def _movie_roots(self) -> list:
        """Raíces FTP donde viven las películas (categorías "movie"), p.ej.
        ["/datos/peliculas/", "/datos/pelispeques"]. Las pelis se guardan
        como archivo suelto en la raíz (plantilla vacía), no en subcarpeta."""
        try:
            cats = self.config_data.get("ftp_categories", {}) or {}
        except Exception:
            return []
        roots = []
        for c in (cats.get("movie") or []):
            try:
                r = (c.get("root") or "").strip()
            except Exception:
                r = ""
            if r and r not in roots:
                roots.append(r)
        return roots

    def _movie_ftp_listings(self, roots: list) -> dict | None:
        """{root: [stems] | None} de los archivos de cada carpeta de pelis
        (None en una raíz = no se pudo listar; [] = vacía/no existe).
        Cacheado _MOVIE_FTP_CACHE_TTL s por (host, puerto, raíces). None
        entero si no hay conexión. Una sola conexión para todas las raíces;
        nunca lanza."""
        key = (self.config_data.get("ftp_host", ""),
               self.config_data.get("ftp_port", 21), tuple(roots))
        now = _time.time()
        with _movie_ftp_cache_lock:
            if (_movie_ftp_cache["key"] == key
                    and now - _movie_ftp_cache["ts"] < _MOVIE_FTP_CACHE_TTL):
                return _movie_ftp_cache["listings"]
        import os as _os
        own_ftp = self._download_requests_ftp()
        if own_ftp is None:
            return None
        listings: dict = {}
        try:
            for root in roots:
                try:
                    names = own_ftp.list_files_checked(root)
                except Exception:
                    names = None
                if names is None:
                    listings[root] = None
                else:
                    listings[root] = [_os.path.splitext(n)[0] for n in names]
        finally:
            try:
                own_ftp.disconnect()
            except Exception:
                pass
        with _movie_ftp_cache_lock:
            _movie_ftp_cache.update(ts=now, key=key, listings=listings)
        return listings

    def _movie_present_on_ftp(self, title, year) -> bool | None:
        """¿Existe de verdad en el FTP un archivo de la peli (*title*,
        *year*)? True si alguna carpeta de pelis tiene un archivo que casa
        (misma regla names_match que el resto); False solo si TODAS las
        raíces se pudieron listar y en ninguna está; None si no se pudo
        comprobar (sin raíces, sin conexión o alguna raíz ilegible) -- en
        ese caso el llamador NO debe negar la presencia. Nunca lanza."""
        try:
            from core import download_requests as _dr
            title = str(title or "").strip()
            if not title:
                return None
            roots = self._movie_roots()
            if not roots:
                return None
            listings = self._movie_ftp_listings(roots)
            if listings is None:
                return None
            all_listed = True
            for root in roots:
                stems = listings.get(root)
                if stems is None:
                    all_listed = False
                    continue
                for stem in stems:
                    if _dr.names_match(title, year, stem, None):
                        return True
            return False if all_listed else None
        except Exception:
            return None

    def _download_request_check_done(self, entry: dict, server_index: dict | None = None) -> str | None:
        """Revisa si lo pedido ya está en el servidor: "done" (ya no
        falta), "stuck" (downloading sin verificar en más de
        STUCK_AFTER_SECONDS), "relaunch" (sustitución sin lanzar como
        tal) o None (sigue pendiente). Mira las filas en
        memoria + completas en caché y, si la serie/peli no tiene fila
        (p. ej. una peli que nunca entró en las listas de Películas),
        pregunta directo al servidor de medios (ver
        _download_requests_server_index, sin TMDB). Sin red salvo ese
        último recurso."""
        from core import download_requests as _dr
        if not isinstance(entry, dict):
            return None
        try:
            tmdb_id = int(entry.get("tmdb_id"))
        except (TypeError, ValueError):
            return None
        media_type = entry.get("media_type")
        season = entry.get("season")
        episode = entry.get("episode")
        if _dr.is_replacement(entry):
            # Sustitución de algo que YA estaba: verlo en el servidor no
            # dice nada (sería done al instante, sin descargar). Solo
            # cuenta una subida de este PC posterior al lanzamiento
            # (replace_since, ver _download_request_launch). Sin
            # replace_since = la web la convirtió en sustitución cuando ya
            # se descargaba como normal: se relanza para registrarla.
            if not entry.get("replace_since"):
                return "relaunch"
            try:
                if _dr.uploaded_request_since(_dr.load_upload_history(), entry,
                                              entry.get("replace_since")):
                    return "done"
            except Exception:
                pass
            return self._download_request_check_done_stuck(entry)
        if media_type == "movie":
            ms_present = False
            for row in (getattr(self, "_movies_results", None) or []):
                try:
                    if int(row.get("tmdb_id")) != tmdb_id:
                        continue
                except (TypeError, ValueError):
                    continue
                if row.get("in_server"):
                    ms_present = True
                break   # el in_server de la caché puede ir atrasado: historial
            if not ms_present and tmdb_id in (server_index or {}).get("movies", set()):
                ms_present = True
            if ms_present:
                # El "in_server" de una peli sale SOLO de Jellyfin/Plex (no
                # hay cruce FTP para películas, a diferencia de las series):
                # puede ser una ficha fantasma (una copia borrada y la
                # biblioteca sin reescanear) y cerraría la solicitud sin que
                # el archivo esté de verdad (real: Dune Parte dos, dada por
                # hecha a las 08:46 con el archivo aún sin subir). Antes de
                # darla por hecha SIN descargar, confirmar en el FTP. Solo se
                # niega si el FTP se pudo mirar y el archivo no está; si no
                # se pudo (None), se confía en el servidor de medios como
                # antes (no se re-descarga algo que sí puede estar).
                if self._movie_present_on_ftp(entry.get("title"),
                                              entry.get("year")) is not False:
                    return "done"
            # Subida por ESTE pc aunque las listas aún no lo reflejen
            # (real: "Sin piedad" subida y la solicitud sin done).
            try:
                if _dr.uploaded_for_request(_dr.load_upload_history(), entry):
                    return "done"
            except Exception:
                pass
            return self._download_request_check_done_stuck(entry)
        row = None
        for r in (self._missing_ep_results or []):
            try:
                if int(r.get("tmdb_id")) == tmdb_id:
                    row = r
                    break
            except (TypeError, ValueError):
                continue
        if row is not None:
            missing = row.get("missing") or {}
            if season is None:
                row_done = not missing
            else:
                eps = missing.get(season, missing.get(str(season), [])) or []
                row_done = (episode not in eps) if episode is not None else not eps
            if row_done:
                return "done"
            # La fila puede decir "falta" porque lo subido cayó en OTRA
            # carpeta (identificado con otro título): el historial local
            # lo confirma igual (ver uploaded_request, nombre original).
            try:
                from core.download_requests import load_upload_history as _luh0
                from core.download_requests import uploaded_for_request as _ur0
                if _ur0(_luh0(), entry):
                    return "done"
            except Exception:
                pass
            return None
        try:
            complete = self._load_complete_series_from_cache() or []
        except Exception:
            complete = []
        for r in complete:
            try:
                if int(r.get("tmdb_id")) == tmdb_id:
                    return "done"
            except (TypeError, ValueError):
                continue
        # Subido por ESTE pc (a mano o por otro flujo): el historial
        # local lo registra aunque la peli/serie no tenga fila en
        # Episodios/Películas (caso real: peli pedida por la web, subida
        # manual, sin rastro en las listas -- el done no llegaba nunca).
        try:
            from core.download_requests import load_upload_history as _luh
            from core.download_requests import uploaded_for_request as _ur
            if _ur(_luh(), entry):
                return "done"
        except Exception:
            pass
        present = (server_index or {}).get("series", {}).get(tmdb_id)
        if present is not None:
            if season is not None and episode is not None:
                return "done" if (int(season), int(episode)) in present else None
            if season is not None:
                try:
                    expected = self._tmdb_expected_episodes(tmdb_id).get(int(season), [])
                except Exception:
                    expected = []
                if expected and all(e in present for e in expected):
                    return "done"
                return None
            try:
                expected_all = self._tmdb_expected_episodes(tmdb_id) or {}
            except Exception:
                expected_all = {}
            if expected_all and all(e in present
                                   for s, eps in expected_all.items() for e in eps):
                return "done"
            return None
        return self._download_request_check_done_stuck(entry)

    @staticmethod
    def _download_request_check_done_stuck(entry: dict) -> str | None:
        """"stuck" si lleva downloading sin verificar más de
        STUCK_AFTER_SECONDS (el worker lo libera para reintento)."""
        from core import download_requests as _dr
        if (isinstance(entry, dict) and entry.get("status") == "downloading"
                and _dr.is_claim_stale(entry, ttl=_dr.STUCK_AFTER_SECONDS)):
            return "stuck"
        return None

    def _download_requests_server_index(self, wanted: dict) -> dict:
        """Presencia directa en el servidor de medios para lo pedido:
        {"movies": {tmdb}, "series": {tmdb: {(s, e)}}}.
        *wanted*: {tmdb: {"media_type", "title", "year"}}.

        Empareja por TMDB exacto O por nombre normalizado (los IDs de
        Jellyfin/Plex a veces están mal -- caso real: peli con Tmdb
        erróneo que solo casa por título; ver core/download_requests
        .names_match, misma regla que la web). Jellyfin primero, Plex
        solo para lo que falte. Lo que falla se omite (sin dato, no
        ausencia). Solo se llama con lo que de verdad hace falta.
        """
        from core import download_requests as _dr

        index: dict = {"movies": set(), "series": {}}
        wanted_movies = {t: v for t, v in (wanted or {}).items()
                         if isinstance(v, dict)
                         and v.get("media_type") == "movie"}
        wanted_tv = {t: v for t, v in (wanted or {}).items()
                     if isinstance(v, dict)
                     and v.get("media_type") != "movie"}
        if not wanted_movies and not wanted_tv:
            return index

        def _as_int(value):
            try:
                return int(value)
            except (TypeError, ValueError):
                return None

        def _find_item(items, tmdb, title, year):
            for it in items or []:
                if not isinstance(it, dict):
                    continue
                if _as_int(it.get("tmdb_id")) == tmdb:
                    return it
            for it in items or []:
                if not isinstance(it, dict):
                    continue
                if _dr.names_match(title, year, it.get("name") or "",
                                   None):
                    return it
            return None

        def _find_by_folder(items, title, year):
            # Último recurso, solo series: la carpeta del servidor cuando
            # Jellyfin identificó mal la ficha. Caso real: la carpeta
            # "Veneno" (2020) figuraba en Jellyfin como "Suave Veneno"
            # (otro tmdb_id y otro nombre); la solicitud de "Veneno 1x01"
            # no se daba nunca por cumplida y se relanzaba cada 4 horas.
            # Por episodio, el done sigue exigiendo el (temporada, episodio).
            for it in items or []:
                if not isinstance(it, dict) or not it.get("folder_name"):
                    continue
                if _dr.names_match(title, year, it.get("folder_name") or "", None):
                    return it
            return None

        jhost = (self.config_data.get("jellyfin_host", "") or "").strip()
        jkey = (self.config_data.get("jellyfin_api_key", "") or "").strip()
        if jhost and jkey:
            try:
                from core import media_server_refresh as _msr
                if wanted_movies:
                    jmovies = _msr.get_jellyfin_movies(jhost, jkey) or []
                    for tmdb, info in wanted_movies.items():
                        if tmdb in index["movies"]:
                            continue
                        if _find_item(jmovies, tmdb, info.get("title"),
                                      info.get("year")) is not None:
                            index["movies"].add(tmdb)
                if wanted_tv:
                    jseries = _msr.get_jellyfin_series(jhost, jkey) or []
                    for tmdb, info in wanted_tv.items():
                        if tmdb in index["series"]:
                            continue
                        item = (_find_item(jseries, tmdb, info.get("title"),
                                           info.get("year"))
                                or _find_by_folder(jseries, info.get("title"),
                                                   info.get("year")))
                        if item is None:
                            continue
                        try:
                            eps = _msr.get_jellyfin_episodes(
                                jhost, jkey, item.get("id"))
                        except Exception:
                            eps = None
                        index["series"][tmdb] = set(eps) if eps else set()
            except Exception:
                pass
        missing_movies = set(wanted_movies) - index["movies"]
        missing_tv = set(wanted_tv) - set(index["series"])
        if (missing_movies or missing_tv):
            phost = (self.config_data.get("plex_host", "") or "").strip()
            ptoken = (self.config_data.get("plex_token", "") or "").strip()
            if phost and ptoken:
                try:
                    from core import media_server_refresh as _msr2
                    if missing_movies:
                        pmovies = _msr2.get_plex_movies(phost, ptoken) or []
                        for tmdb in missing_movies:
                            info = wanted_movies[tmdb]
                            if _find_item(pmovies, tmdb, info.get("title"),
                                           info.get("year")) is not None:
                                index["movies"].add(tmdb)
                    if missing_tv:
                        pseries = _msr2.get_plex_series(phost, ptoken) or []
                        for tmdb in missing_tv:
                            info = wanted_tv[tmdb]
                            item = (_find_item(pseries, tmdb,
                                               info.get("title"),
                                               info.get("year"))
                                    or _find_by_folder(pseries, info.get("title"),
                                                       info.get("year")))
                            if item is None:
                                continue
                            try:
                                eps = _msr2.get_plex_episodes(
                                    phost, ptoken, item.get("rating_key"))
                            except Exception:
                                eps = None
                            index["series"][tmdb] = set(eps) if eps else set()
                except Exception:
                    pass
        return index

    def _download_request_canonical(self, entry: dict) -> tuple[str, str]:
        """(título, año) canónicos vía TMDB para construir la query de
        aMule (respeta series_search_patterns); si TMDB falla, lo que
        traiga la solicitud tal cual.

        Con tmdb_id numérico se pide LA ficha (get_movie/tv_details), no
        una búsqueda por texto: search_multi ordena por popularidad y con
        títulos cortos devuelve OTRA obra ("Piper" → "La partitura", más
        popular), descargando la película equivocada (real, 10/10/2026)."""
        title = str(entry.get("title") or "").strip()
        year = str(entry.get("year") or "").strip()
        if not title:
            return title, year
        try:
            tid = int(entry.get("tmdb_id") or 0)
        except (TypeError, ValueError):
            tid = 0
        if tid:
            try:
                if entry.get("media_type") == "movie":
                    det = self.tmdb.get_movie_details(tid)
                    return ((det.get("title") or det.get("original_title") or title).strip()
                            or title,
                            ((det.get("release_date") or "")[:4] or year))
                det = self.tmdb.get_tv_details(tid)
                return ((det.get("name") or det.get("original_name") or title).strip()
                        or title,
                        ((det.get("first_air_date") or "")[:4] or year))
            except Exception:
                pass
        try:
            prefer = "movie" if entry.get("media_type") == "movie" else "tv"
            results = self.tmdb.search_multi(title, prefer_type=prefer)
            if results:
                info = self.tmdb.build_media_info(results[0])
                return (info.title or title), (info.year or year)
        except Exception:
            pass
        return title, year

    def _download_request_targets(self, entry: dict, name: str) -> list:
        """Qué descargar para la solicitud: lista de ("episode", s, e),
        ("season_pack", s) o [("movie",)]. Serie/temporada se expanden a
        episodios (hueco de la fila si se conoce, si no lo emitido según
        TMDB), con tope _DOWNLOAD_REQUESTS_EXPAND_CAP; si no hay
        episodios localizables, un pack de temporada como último recurso."""
        media_type = entry.get("media_type")
        season = entry.get("season")
        episode = entry.get("episode")
        if media_type == "movie":
            return [("movie",)]
        if season is not None and episode is not None:
            try:
                return [("episode", int(season), int(episode))]
            except (TypeError, ValueError):
                return []
        try:
            tmdb_id = int(entry.get("tmdb_id"))
        except (TypeError, ValueError):
            return []
        wanted = {}
        for r in (self._missing_ep_results or []):
            try:
                if int(r.get("tmdb_id")) == tmdb_id:
                    wanted = r.get("missing") or {}
                    break
            except (TypeError, ValueError):
                continue
        if not wanted:
            try:
                expected = self._tmdb_expected_episodes(tmdb_id) or {}
            except Exception:
                expected = {}
            wanted = expected
        if season is not None:
            eps = wanted.get(season, wanted.get(str(season), [])) or []
            if eps:
                return [("episode", int(season), int(e))
                        for e in eps[:self._DOWNLOAD_REQUESTS_EXPAND_CAP]]
            return [("season_pack", int(season))]
        targets = []
        for s in sorted(wanted, key=lambda x: int(x)):
            for e in wanted.get(s, []) or []:
                targets.append(("episode", int(s), int(e)))
                if len(targets) >= self._DOWNLOAD_REQUESTS_EXPAND_CAP:
                    _log.warning("Solicitudes: %s supera el tope de %d descargas por ciclo",
                                 entry.get("title"), self._DOWNLOAD_REQUESTS_EXPAND_CAP)
                    return targets
        if targets:
            return targets
        # Serie sin hueco conocido ni TMDB: al menos un pack T1.
        return [("season_pack", 1)]

    def _download_request_launch(self, data: dict, req_id: str):
        """Lanza en aMule lo que pide la solicitud (ya reclamada por este
        equipo): devuelve (nuevo_data, lanzó_algo). Todo ok -> mark
        downloading; todo falla -> release con el motivo (suelta el claim
        para que otro equipo lo reintente, con intentos acotados)."""
        from core import download_requests as _dr
        from core.amule_download import ALREADY_COMPLETED_REASON, LOW_SPACE_REASON
        from core.amule_search import build_amule_query, build_amule_season_query
        entry = data.get(req_id) or {}
        user = self._download_requests_user()
        name, year = self._download_request_canonical(entry)
        if not name:
            return _dr.release(data, req_id, user=user, error="sin título"), False
        is_movie = entry.get("media_type") == "movie"
        try:
            templates = self.config_data.get("series_search_patterns", {}) or {}
        except Exception:
            templates = {}
        try:
            prefers = bool(self._series_prefers_castellano(name))
        except Exception:
            prefers = False
        try:
            typical = self._typical_size_for_series(name, entry.get("season"))
        except Exception:
            typical = None
        try:
            targets = self._download_request_targets(entry, name)
        except Exception:
            targets = []
        if not targets:
            return _dr.release(data, req_id, user=user, error="sin objetivos"), False
        ok_any = False
        already_done = False
        last_error = ""
        hashes = []
        # Sustituir: no vale el archivo que ya hay (sus hashes quedaron
        # guardados al lanzarlo la primera vez) -- si no, se descargaría
        # idéntico y la sustitución no cambiaría nada.
        old_hashes = set()
        if _dr.is_replacement(entry):
            try:
                old_hashes = {str(h).lower() for h in (entry.get("amule_hashes") or [])
                              if str(h).strip()}
            except Exception:
                old_hashes = set()
        for target in targets:
            query = ""
            try:
                if target[0] == "movie":
                    query = build_amule_query(name, None, None, year, templates, prefers)
                    ok, motivo, _h = self._auto_amule_download_series(
                        query, is_movie=True, expected_year=int(year) if str(year).isdigit() else None,
                        exclude_hashes=old_hashes,
                        origin={"tmdb_id": entry.get("tmdb_id"), "media_type": "movie",
                                "title": name, "year": year})
                elif target[0] == "season_pack":
                    query = build_amule_season_query(name, target[1], templates, prefers)
                    ok, motivo, _h = self._auto_amule_download_series(query, is_movie=False,
                                                                       exclude_hashes=old_hashes,
                                                                       origin={"tmdb_id": entry.get("tmdb_id"),
                                                                               "media_type": "tv", "title": name,
                                                                               "season": target[1]})
                else:
                    _t, s, e = target
                    query = build_amule_query(name, s, e, year, templates, prefers)
                    ok, motivo, _h = self._auto_amule_download_series(
                        query, is_movie=False, typical_size=typical, exclude_hashes=old_hashes,
                        expected_year=int(year) if str(year).isdigit() else None,
                        score_query=build_amule_query(name, s, e, year),
                        origin={"tmdb_id": entry.get("tmdb_id"), "media_type": "tv",
                                "title": name, "season": s, "episode": e})
            except Exception as ex:
                ok, motivo, _h = False, str(ex)[:200], ""
            if not ok and motivo in (_dr.AMULE_UNAVAILABLE, LOW_SPACE_REASON):
                # Estado del equipo/servidor, no fallo de lo pedido: no se
                # sigue probando objetivos (cada uno espera el timeout de
                # conexión) y luego se suelta SIN gastar intento (espera a
                # tener aMule o espacio). Con datos2 casi lleno, igual que
                # con aMule cerrado: la solicitud se queda pendiente.
                last_error = motivo
                if motivo == LOW_SPACE_REASON:
                    _log.info("Solicitudes: %s sin lanzar: datos2 por debajo del mínimo, se espera a liberar espacio",
                              _dr.describe(entry))
                else:
                    _log.warning("Solicitudes: %s sin lanzar: aMule no responde en este equipo",
                                 _dr.describe(entry))
                break
            if not ok and motivo == ALREADY_COMPLETED_REASON:
                # aMule ya lo tiene bajado (en Incoming, esperando a
                # AutoWatcher, o ya subido): no es un fallo. Antes se
                # soltaba con intento gastado y la web acababa en
                # "Fallida" algo que se subía minutos después (real: Sin
                # piedad). Queda "downloading" con su hash: check_done da
                # el done al subirse y lost_in_amule la suelta si el
                # archivo ya no está en ningún sitio.
                _log.info("Solicitudes: %s ya estaba descargada en aMule, se espera a que se suba",
                          _dr.describe(entry))
                ok = already_done = True
            if ok:
                ok_any = True
                if _h:
                    hashes.append(_h)
            else:
                last_error = motivo
                _log.warning("Solicitudes: %s no se pudo lanzar (%s): %s",
                             _dr.describe(entry), query, motivo)
        if ok_any:
            _log.info("Solicitudes: %s en descarga", _dr.describe(entry))
            nd = _dr.mark_status(data, req_id, "downloading", user=user)
            if nd is None:
                # Carrera: otro equipo reclamó entre medias -- la descarga
                # está lanzada en aMule pero sin estado persistido: NO
                # cantar éxito (antes devolvía (None, True), huérfana y
                # sin hashes para el watchdog).
                _log.warning("Solicitudes: %s se lanzó pero otro equipo reclamó a la vez; "
                             "se suelta para reintentar", _dr.describe(entry))
                return None, False
            if hashes:
                # Para ver luego si sigue en aMule (ver _dr.lost_in_amule).
                nd = _dr.set_amule_hashes(nd, req_id, hashes) or nd
            # Para el motivo si luego se da por perdida (ver el "lost" del
            # ciclo): no es lo mismo que una descarga desaparecida.
            nd = {**nd, req_id: {**(nd.get(req_id) or {}), "amule_completed": already_done}}
            if _dr.is_replacement(entry):
                self._download_request_record_replacement(entry, name, year)
                nd = _dr.mark_replacement_launched(nd, req_id) or nd
            return nd, True
        if last_error in (_dr.AMULE_UNAVAILABLE, LOW_SPACE_REASON):
            # Sin gastar intento: que la coja un equipo con aMule, o se
            # reintente cuando datos2 tenga espacio. No es un fallo de lo
            # pedido, así que la web no debe darla por "Fallida".
            return _dr.unclaim(data, req_id, user=user, error=last_error), False
        _log.warning("Solicitudes: %s no se pudo lanzar (%s)", _dr.describe(entry),
                     last_error or "no encontrado")
        return _dr.release(data, req_id, user=user, error=last_error or "no encontrado"), False

    def _download_request_record_replacement(self, entry: dict, name: str, year: str):
        """Sustitución pedida desde la web: registra el pendiente
        "request" de core/slim_pending.py para que AutoWatcher suba lo
        que llegue aunque ya exista en el servidor y borre el viejo
        DESPUÉS (mismo flujo que el reemplazo por adelgazamiento). Solo
        con la descarga ya lanzada. Sin hilos GUI aquí dentro."""
        try:
            from core import download_requests as _dr
            from core.slim_pending import record as _record_pending, norm_key
            is_movie = entry.get("media_type") == "movie"
            try:
                added_by = str(self.config_data.get("app_user_name", "") or "").strip()
            except Exception:
                added_by = ""
            _record_pending({
                "kind": "request",
                "media_type": "movie" if is_movie else "tv",
                "key_norm": norm_key(name),
                "tmdb_id": int(entry.get("tmdb_id")),
                "season": None if is_movie else entry.get("season"),
                "episode": None if is_movie else entry.get("episode"),
                "year": str(year or "") if is_movie else "",
                "heavy_remote_file": "",
                "heavy_size": 0,
                "max_light_size": 0,
                "query": "",
                "added_ts": _time.time(),
                "added_by": added_by or str(entry.get("requested_by") or ""),
            })
            _log.info("Solicitudes: %s es sustitución, se reemplazará al llegar",
                      _dr.describe(entry))
        except Exception:
            _log.exception("Solicitudes: no se pudo registrar la sustitución")
