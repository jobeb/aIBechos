"""Centro de actividad (pestaña "Actividad"): reúne en una vista de alto nivel
las subidas en curso, el estado del autocompletado (⚡) de cada serie, las
(pre)solicitudes de la web y las tareas de fondo del sistema.

Mixin sin interfaz que hereda QtAppCore (gui_qt/core_host.py). Lo puro (formato
y correlación) está en core/activity_center.py; aquí solo se leen los mapas y el
estado del host y se registran las tareas de fondo. La cola de aMule la lee la
vista en segundo plano y la pasa a _activity_snapshot (None si no se pudo leer).

Registro de tareas de fondo (_activity_task): cada proceso largo (sincronización
de visionado, liberar espacio, comprobación de doblaje, datos compartidos…) se
envuelve en `with self._activity_task(clave, etiqueta, detalle):` y aparece como
una fila "sistema" mientras dura. Vigilante de carpeta, escaneo de episodios y
prioridad en aMule no se registran: su estado ya vive en el host y se lee aquí.

Del anfitrión usa: config_data, files, _missing_ep_results, _movies_results,
_missing_ep_scanning, _spanish_dub_cache, _auto_complete_series(),
_dub_cutoff_for_series(), watcher_running(), _watcher, _manual_search_priority,
_download_requests_last_data y _activity_tasks.
"""

import time as _time
from contextlib import contextmanager

from core import activity_center
from core.missing_episodes import ep_dub_status

# Las solicitudes web dejan de considerarse "en curso" si el worker no las
# refresca en este tiempo (mismo criterio que _auto_requested_episodes).
_REQUESTS_MAX_AGE = 2 * 3600


class ActivityMixin:
    # ── Registro de tareas de fondo ────────────────────────────────────
    def _activity_begin(self, key: str, label: str, detail: str = "", icon: str = "") -> None:
        tasks = getattr(self, "_activity_tasks", None)
        if tasks is None:
            tasks = self._activity_tasks = {}
        tasks[key] = {"label": label, "detail": detail, "icon": icon,
                      "ts": _time.time()}

    def _activity_end(self, key: str) -> None:
        tasks = getattr(self, "_activity_tasks", None)
        if tasks:
            tasks.pop(key, None)

    @contextmanager
    def _activity_task(self, key: str, label: str, detail: str = "", icon: str = ""):
        """Marca una tarea de fondo mientras dura el bloque (pase lo que pase)."""
        self._activity_begin(key, label, detail, icon)
        try:
            yield
        finally:
            self._activity_end(key)

    def _run_tracked(self, key, label, detail, icon, fn, *args, **kwargs):
        """Ejecuta *fn* registrada como tarea de fondo (para usar como target de
        un hilo: `Thread(target=self._run_tracked, args=(..., worker, a, b))`)."""
        with self._activity_task(key, label, detail, icon):
            return fn(*args, **kwargs)

    # ── Nombre de serie ────────────────────────────────────────────────
    def _activity_series_name(self, tmdb_id) -> str:
        """Nombre de una serie con ⚡: de Episodios, si no de Recomendado, si no
        de la caché en disco. "" si no se encuentra (la fila cae a "Serie id")."""
        tid = str(tmdb_id)
        for r in (self._missing_ep_results or []):
            if str(r.get("tmdb_id")) == tid and r.get("name"):
                return r["name"]
        for r in (getattr(self, "_movies_results", None) or []):
            if (r.get("media_type") == "tv" and str(r.get("tmdb_id")) == tid
                    and r.get("title")):
                return r["title"]
        try:
            from core.missing_episodes_cache import load_cache
            c = dict(load_cache()).get(tid)
            if c and c.get("name"):
                return c["name"]
        except Exception:
            pass
        return ""

    # ── Bloqueo por doblaje ────────────────────────────────────────────
    def _activity_blocked_eps(self, auto_series) -> set:
        """{(tmdb_str, season_str, ep_str)} de los episodios en el mapa de
        reintentos que NO se descargan por falta de doblaje al castellano
        confirmado (con "download_undubbed" apagado). Son los que, si no, se
        mostrarían como un reintento que nunca llega (ver Los Green)."""
        if self.config_data.get("download_undubbed", False):
            return set()
        retries = self.config_data.get("missing_ep_auto_retries") or {}
        dub_cache = self._spanish_dub_cache or {}
        blocked = set()
        for tid in (str(t) for t in auto_series):
            r = retries.get(tid)
            if not r:
                continue
            ai = next((x.get("ai_verdict") for x in (self._missing_ep_results or [])
                       if str(x.get("tmdb_id")) == tid), None)
            cutoff = self._dub_cutoff_for_series(int(tid), ai) if tid.isdigit() else None
            dub_eps = (dub_cache.get(tid) or {}).get("episodes") or {}
            for s_str, eps in r.items():
                for ep_str in eps:
                    try:
                        status = ep_dub_status(int(s_str), int(ep_str), dub_eps, cutoff)
                    except (TypeError, ValueError):
                        status = None
                    if status is False:
                        blocked.add((tid, s_str, ep_str))
        return blocked

    # ── Tareas de fondo del sistema ────────────────────────────────────
    def _activity_system_items(self) -> list:
        """Las tareas de fondo activas: las registradas (_activity_tasks) más el
        vigilante de carpeta, el escaneo de episodios y la prioridad en aMule,
        cuyo estado ya vive en el host."""
        items = []
        # Vigilante de carpeta (AutoWatcher)
        try:
            if self.watcher_running():
                w = getattr(self, "_watcher", None)
                n = len(getattr(w, "_in_progress", None) or ())
                folder = self.config_data.get("watch_folder", "") or ""
                items.append({"icon": "👁", "label": "Modo Auto (vigilante de carpeta)",
                              "phase": (f"Procesando {n} archivo(s)" if n
                                        else "Vigilando la carpeta"),
                              "detail": folder})
        except Exception:
            pass
        # Escaneo de episodios que faltan en segundo plano
        if getattr(self, "_missing_ep_scanning", False):
            items.append({"icon": "🔎", "label": "Episodios que faltan",
                          "phase": "Comprobando el servidor en segundo plano", "detail": ""})
        # Prioridad en aMule (una sola búsqueda a la vez)
        prio = getattr(self, "_manual_search_priority", None)
        if prio is not None:
            try:
                if prio.background_active():
                    items.append({"icon": "🛡", "label": "aMule",
                                  "phase": "Búsqueda automática en curso", "detail": ""})
                elif prio.active():
                    items.append({"icon": "🛡", "label": "aMule",
                                  "phase": "Protegiendo tu búsqueda",
                                  "detail": f"{int(prio.seconds_left())}s"})
            except Exception:
                pass
        # Tareas registradas (watch-sync, liberar espacio, doblaje, datos compartidos…)
        for t in (getattr(self, "_activity_tasks", None) or {}).values():
            items.append({"icon": t.get("icon", "⚙"), "label": t.get("label", ""),
                          "phase": t.get("detail", ""), "detail": ""})
        return items

    # ── Solicitudes de la web ──────────────────────────────────────────
    def _activity_web_requests(self) -> list:
        """Las (pre)solicitudes de la web en curso según la última cola que leyó
        el worker (core/app_download_requests.py), si es reciente."""
        snap = getattr(self, "_download_requests_last_data", None)
        if not snap or _time.time() - float(snap[0]) > _REQUESTS_MAX_AGE:
            return []
        out = []
        for e in (snap[1] or {}).values():
            if (isinstance(e, dict)
                    and e.get("status") in ("pending", "claimed", "downloading", "waiting")
                    and not e.get("replace")):
                out.append(e)
        return out

    # ── Foto completa ──────────────────────────────────────────────────
    def _activity_snapshot(self, amule_queue=None):
        """Devuelve (rows, summary) para la pestaña Actividad. *amule_queue*:
        {hash_hex: item} si la vista pudo leer la cola de aMule, o None. Barato:
        solo lee memoria y config, nunca la red."""
        auto_series = self._auto_complete_series()
        names = {str(t): self._activity_series_name(t) for t in auto_series}
        me = (self.config_data.get("app_user_name", "") or "").strip()

        system = activity_center.build_system_rows(self._activity_system_items())
        uploads = []
        for e in getattr(self, "files", []):
            st = getattr(e, "status", "")
            if st in ("subiendo", "en_cola"):
                uploads.append({
                    "label": getattr(e, "new_name", "") or getattr(e, "name", ""),
                    "status": st,
                    "progress": float(getattr(e, "ftp_progress", 0.0) or 0.0)})
        upload_rows = activity_center.build_upload_rows(uploads)
        request_rows = activity_center.build_request_rows(self._activity_web_requests(), me)
        auto_rows = activity_center.build_auto_rows(
            auto_series=auto_series, series_names=names,
            retries_map=self.config_data.get("missing_ep_auto_retries") or {},
            unstuck_map=self.config_data.get("missing_ep_auto_downloads") or {},
            amule_queue=amule_queue, now=_time.time(),
            blocked_eps=self._activity_blocked_eps(auto_series))

        rows = system + upload_rows + request_rows + auto_rows
        return rows, activity_center.summarize(rows, len(auto_series))

    def _activity_has_downloads(self) -> bool:
        """True si alguna serie con ⚡ tiene descargas apuntadas (mapa unstuck):
        solo entonces vale la pena que la vista lea la cola de aMule."""
        unstuck = self.config_data.get("missing_ep_auto_downloads") or {}
        return any(str(t) in unstuck and unstuck[str(t)]
                   for t in self._auto_complete_series())
