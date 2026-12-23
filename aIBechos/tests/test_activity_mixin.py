"""El mixin del Centro de actividad (core/app_activity.py) cablea los mapas y el
estado del host con la lógica pura de core/activity_center.py, y lleva el
registro de tareas de fondo."""

import time
from types import SimpleNamespace

from core import activity_center as ac
from core.app_activity import ActivityMixin


class _Cfg(dict):
    def get(self, k, d=None):
        return super().get(k, d)


class _Host(ActivityMixin):
    def __init__(self, **cfg):
        self.config_data = _Cfg(**cfg)
        self.files = []
        self._missing_ep_results = [{"tmdb_id": 100, "name": "Dandadan"}]
        self._movies_results = []
        self._auto = set()
        self._activity_tasks = {}
        self._spanish_dub_cache = {}
        self._missing_ep_scanning = False
        self._manual_search_priority = None
        self._watcher = None
        self._download_requests_last_data = None

    def _auto_complete_series(self):
        return set(self._auto)

    def _dub_cutoff_for_series(self, tmdb_id, ai=None):
        return {}

    def watcher_running(self):
        return False


# ── Registro de tareas de fondo ──

def test_activity_task_registra_y_limpia():
    h = _Host()
    with h._activity_task("k", "Etiqueta", "detalle", "🔧"):
        assert "k" in h._activity_tasks
        assert h._activity_tasks["k"]["label"] == "Etiqueta"
    assert "k" not in h._activity_tasks


def test_run_tracked_libera_aunque_falle():
    h = _Host()

    def boom():
        raise RuntimeError("x")
    try:
        h._run_tracked("k", "L", "", "", boom)
    except RuntimeError:
        pass
    assert "k" not in h._activity_tasks


# ── Nombre ──

def test_nombre_de_serie_desde_episodios():
    h = _Host()
    assert h._activity_series_name(100) == "Dandadan"
    assert h._activity_series_name(999) == ""


# ── Bloqueo por doblaje ──

def test_blocked_eps_detecta_sin_doblaje():
    h = _Host(download_undubbed=False,
              missing_ep_auto_retries={"100": {"1": {"5": {"tries": 3, "ts": 0}}}})
    h._auto = {"100"}
    h._spanish_dub_cache = {"100": {"episodes": {"1x05": False}}}
    blocked = h._activity_blocked_eps(h._auto)
    assert ("100", "1", "5") in blocked


def test_blocked_eps_vacio_si_se_permite_sin_doblaje():
    h = _Host(download_undubbed=True,
              missing_ep_auto_retries={"100": {"1": {"5": {"tries": 3, "ts": 0}}}})
    h._auto = {"100"}
    h._spanish_dub_cache = {"100": {"episodes": {"1x05": False}}}
    assert h._activity_blocked_eps(h._auto) == set()


# ── Solicitudes web ──

def test_web_requests_recientes():
    h = _Host()
    h._download_requests_last_data = (time.time(), {
        "r1": {"status": "downloading", "media_type": "tv", "season": 2,
               "episode": 1, "title": "S", "claimed_by": "Efrén"},
        "r2": {"status": "done", "title": "x"},
    })
    reqs = h._activity_web_requests()
    assert len(reqs) == 1
    assert reqs[0]["status"] == "downloading"


def test_web_requests_viejas_se_ignoran():
    h = _Host()
    h._download_requests_last_data = (time.time() - 3 * 3600, {
        "r1": {"status": "pending", "title": "x"}})
    assert h._activity_web_requests() == []


# ── Tareas de sistema ──

def test_system_items_escaneo_y_registro():
    h = _Host()
    h._missing_ep_scanning = True
    h._activity_begin("tarea", "Mi tarea", "en curso", "🔧")
    items = h._activity_system_items()
    labels = [i["label"] for i in items]
    assert "Episodios que faltan" in labels
    assert "Mi tarea" in labels


# ── Foto completa ──

def test_snapshot_reune_subida_bloqueo_y_sistema():
    h = _Host(download_undubbed=False,
              missing_ep_auto_retries={"100": {"1": {"5": {"tries": 3, "ts": 0}}}},
              missing_ep_auto_downloads={})
    h._auto = {"100"}
    h._spanish_dub_cache = {"100": {"episodes": {"1x05": False}}}
    h._missing_ep_scanning = True
    h.files = [SimpleNamespace(status="subiendo", new_name="cap.mkv",
                               name="cap.mkv", ftp_progress=0.5)]

    rows, summary = h._activity_snapshot(None)
    kinds = [r["kind"] for r in rows]
    assert ac.SYSTEM in kinds      # escaneo
    assert ac.UPLOAD in kinds      # subida
    assert ac.BLOCKED in kinds     # Los Green: sin doblaje
    assert "1 esperando doblaje" in summary


def test_has_downloads():
    h = _Host(missing_ep_auto_downloads={"100": {"1": {"1": {"primary_hash": "H"}}}})
    h._auto = {"100"}
    assert h._activity_has_downloads() is True
    h2 = _Host(missing_ep_auto_downloads={})
    h2._auto = {"100"}
    assert h2._activity_has_downloads() is False
