"""Pestaña Info (gui_qt/info/): contenedor perezoso con Historial,
Solicitudes web, Protegidos, Sincronizar visionado y Estadísticas;
Solicitudes separada del Historial, con Cancelar por fila activa."""

import os
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")

from PySide6.QtCore import QObject, Signal  # noqa: E402

from gui_qt.actions import ActionsRole  # noqa: E402
from gui_qt.info.tab import SPECS, InfoTab  # noqa: E402


class _Ctx(QObject):
    status = Signal(object, object)
    reservations_changed = Signal()

    def set_status(self, *a):
        pass

    def sync_reservations(self):
        pass


class _Cfg(dict):
    def get(self, key, default=None):
        return dict.get(self, key, default)

    def set(self, key, value):
        self[key] = value

    def save(self):
        pass


class _Host:
    def __init__(self):
        self.ctx = _Ctx()
        self.window = None
        self.config_data = _Cfg({"app_user_name": "Jose"})
        self.tmdb = object()
        self._reservations = {}
        self._shared_activity_history = []
        self._web_requests_rows = []
        self._web_requests_error = ""
        self._history_all = []
        self._history_visible = False
        self._requests_visible = False
        self._stats_visible = False
        self._last_web_requests_sync_ts = 0.0
        self._shared_category_stats = {}
        self._shared_upload_stats = {}
        self._shared_deletion_stats = {}
        self._shared_slim_stats = {}
        self._shared_category_upload_stats = {}
        self._shared_free_space_by_disk = {}
        self.history_view = None
        self.requests_view = None
        self.info_view = None
        self.cancelled = []

    def after(self, ms, fn):
        fn()

    def _load_history(self):
        return []

    def _load_history_combined(self):
        return []

    def _history_entry_matches(self, entry, query):
        return True

    def _sync_activity_history_from_ftp(self):
        pass

    def _sync_web_requests_history(self):
        pass

    def _quota_status(self, user):
        return 0.0, 10.0, "#fff", ""

    def _load_watch_sync_history(self):
        return []

    def _sync_upload_stats_from_ftp(self):
        pass

    def _sync_category_stats_from_ftp(self):
        pass

    def _sync_deletion_stats_from_ftp(self):
        pass

    def _sync_slim_stats_from_ftp(self):
        pass

    def _sync_category_upload_stats_from_ftp(self):
        pass

    def _cancel_web_request(self, req_id):
        self.cancelled.append(req_id)
        return True

    # Subpestaña Actividad (gui_qt/activity/tab.py)
    def _activity_snapshot(self, amule_queue=None):
        return [], ""

    def _activity_has_downloads(self):
        return False


def _req(rid, status):
    return {"kind": "solicitud", "id": rid, "ts": 1.0, "name": f"Peli {rid}",
            "person": "Jose", "status": status, "status_es": status, "detail": ""}


def _info(qtbot):
    from gui_qt.bridge import install
    install()
    info = InfoTab(_Host())
    qtbot.addWidget(info)
    return info


def test_subpestanas_y_claves(qtbot):
    info = _info(qtbot)
    assert [t for t, _k, _c in SPECS] == ["📋 Historial", "🌐 Solicitudes web", "🔒 Protegidos",
                                          "🔄 Sincronizar visionado", "📊 Estadísticas", "🛰 Actividad"]
    assert info.current_key() == "history"
    assert set(info.pages) == {"history"}  # perezoso: solo la visible
    for i, expected in enumerate(["history", "requests", "protected", "watch_sync", "stats", "activity"]):
        info.tabs.setCurrentIndex(i)
        assert info.current_key() == expected
    assert set(info.pages) == {"history", "requests", "protected", "watch_sync", "stats", "activity"}
    assert isinstance(info.host.history_view, object)
    assert isinstance(info.host.requests_view, object)


def test_historial_sin_solicitudes(qtbot):
    info = _info(qtbot)
    hist = info.pages["history"]
    assert not hasattr(hist, "requests")
    hist.refresh()
    assert "Historial" in hist.title.text()


def test_solicitudes_con_cancel(qtbot, monkeypatch):
    info = _info(qtbot)
    info.tabs.setCurrentIndex(1)
    req = info.pages["requests"]
    req.host._web_requests_rows = [_req("a", "pending"), _req("b", "done"), _req("c", "failed")]
    req.refresh()
    assert len(req.model.rows) == 3
    assert "3" in req.title.text()
    acts = req.model.data(req.model.index(0, 7), ActionsRole)
    assert [(a.id, a.enabled) for a in acts] == [("search", True), ("download", True),
                                                ("cancel", True)]
    acts_done = req.model.data(req.model.index(1, 7), ActionsRole)
    assert [(a.id, a.enabled) for a in acts_done] == [("search", True), ("download", False),
                                                      ("cancel", False)]
    acts_failed = req.model.data(req.model.index(2, 7), ActionsRole)
    assert [(a.id, a.enabled) for a in acts_failed] == [("search", True), ("download", True),
                                                        ("cancel", False)]
    import gui_qt.info.requests as rq
    monkeypatch.setattr(rq, "confirm", lambda *a, **k: True)
    req._on_action(req.model.index(0, 7), "cancel")
    qtbot.wait(500)
    assert req.host.cancelled == ["a"]


def test_solicitud_buscar_a_mano(qtbot):
    info = _info(qtbot)
    info.tabs.setCurrentIndex(1)
    req = info.pages["requests"]
    req.host._web_requests_rows = [_req("a", "pending")]
    req.refresh()
    searched = []
    req.host.window = SimpleNamespace(amule_search=lambda *a, **k: searched.append((a, k)))
    req.host._web_request_search_query = lambda entry: ("Peli a 1x01", None, False)
    req._on_action(req.model.index(0, 7), "search")
    qtbot.wait(500)
    assert searched == [(("Peli a 1x01",), {"expected_year": None, "is_movie": False})], searched


def test_solicitud_descarga_ahora(qtbot):
    info = _info(qtbot)
    info.tabs.setCurrentIndex(1)
    req = info.pages["requests"]
    req.host._web_requests_rows = [_req("a", "pending")]
    req.refresh()
    launched = []
    req.host._download_now_request = lambda rid: launched.append(rid) or "Lanzada: Peli a"
    req.host._last_web_requests_sync_ts = 1.0
    req._on_action(req.model.index(0, 7), "download")
    qtbot.wait(500)
    assert launched == ["a"]


def test_reenvios_shown_hidden(qtbot):
    info = _info(qtbot)
    info.on_shown()
    assert info.host._history_visible is True
    info.tabs.setCurrentIndex(1)
    assert info.host._requests_visible is True
    info.on_hidden()
    assert info.host._history_visible is False
    assert info.host._requests_visible is False


def test_vistas_con_menu_contextual(qtbot):
    from PySide6.QtCore import Qt
    info = _info(qtbot)
    for i in range(5):
        info.tabs.setCurrentIndex(i)
    for key in ("history", "requests", "protected"):
        page = info.pages[key]
        assert page.view.contextMenuPolicy() == Qt.CustomContextMenu, key


def test_historial_omitidos_y_cancelados_con_motivo(qtbot):
    from PySide6.QtCore import Qt
    from gui_qt.history.tab import H_DEST, H_STATE, HistoryModel
    m = HistoryModel()
    m.set_rows([
        {"filename": "a.mkv", "status": "ok", "remote": "/datos2/series/Girls/Temporada 05//Girls 5x04.mkv"},
        {"filename": "b.mkv", "status": "omitido", "remote": "/series/b.mkv",
         "error_msg": "Ya existía en el servidor (omitido a mano)"},
        {"filename": "c.mkv", "status": "cancelado", "remote": "", "error_msg": "Subida cancelada a mano"},
    ])
    assert m.data(m.index(0, H_DEST)) == "/datos2/series/Girls/Temporada 05/Girls 5x04.mkv"
    assert m.data(m.index(1, H_DEST)) == "Ya existía en el servidor (omitido a mano)"
    assert m.data(m.index(1, H_STATE)) == "Omitido"
    assert m.data(m.index(2, H_STATE)) == "Cancelado"
    assert m.data(m.index(1, 7), ActionsRole)[0].enabled          # con ruta: reintentable
    assert not m.data(m.index(2, 7), ActionsRole)[0].enabled      # sin ruta: no


def test_historial_tipo_adelgazar(qtbot):
    from gui_qt.history.tab import H_KIND, HistoryModel, upload_summary
    m = HistoryModel()
    rows = [{"filename": "a.mkv", "status": "ok", "remote": "/p/a.mkv", "size": 5},
            {"filename": "b.mkv", "status": "ok", "remote": "/p/b.mkv", "size": 7, "slim": True},
            {"kind": "borrado", "name": "c", "reason": "x"}]
    m.set_rows(rows)
    assert [m.data(m.index(i, H_KIND)) for i in range(3)] == ["Subida", "Adelgazar", "Borrado"]
    assert upload_summary(rows).startswith("2 subidas"), "la ligera cuenta como subida"


def test_historial_tipo_reasignacion(qtbot):
    from PySide6.QtCore import Qt
    from gui_qt.history.tab import H_DEST, H_KIND, HistoryModel, upload_summary
    m = HistoryModel()
    rows = [{"filename": "a.mkv", "status": "ok", "remote": "/datos2/pelis/El jinete del dragon.mkv",
             "kind": "reasignacion", "old_remote": "/datos2/pelis/El jinete.mkv"}]
    m.set_rows(rows)
    assert m.data(m.index(0, H_KIND)) == "Reasignación"
    # Enseña dónde está ahora; el tooltip, de dónde se movió.
    assert m.data(m.index(0, H_DEST)) == "/datos2/pelis/El jinete del dragon.mkv"
    assert "Antes: /datos2/pelis/El jinete.mkv" in m.data(m.index(0, H_DEST), Qt.ToolTipRole)
    # Una reasignación NO cuenta como subida nueva en el resumen.
    assert upload_summary(rows) == ""
    # Se puede volver a reasignar (acción ✏ de la fila), no reintentar.
    assert m.data(m.index(0, 7), ActionsRole)[0].id == "reassign"


def test_load_history_combined_mezcla_y_ordena():
    from core.app_history_core import HistoryCoreMixin
    host = SimpleNamespace(
        _load_history=lambda: [{"filename": "a.mkv", "status": "ok", "remote": "/p/a.mkv", "ts": 100}],
        _load_deletion_history=lambda: [{"name": "viejo", "reason": "vista", "ts": 50, "status": "ok"}])
    combined = HistoryCoreMixin._load_history_combined(host)
    # Ordenado por fecha ascendente; el borrado queda etiquetado "borrado".
    assert [e.get("ts") for e in combined] == [50, 100]
    assert combined[0]["kind"] == "borrado"
    assert "kind" not in combined[1]   # la subida no se toca


def test_save_history_reasignacion_no_duplica_estadisticas(tmp_path):
    import threading
    from core.app_files_core import FilesCoreMixin
    pushed = []
    stats = []
    host = SimpleNamespace(config_data={"app_user_name": "Jose"}, _history_lock=threading.Lock(),
                           _history_path=lambda: tmp_path / "h.json", _load_history=lambda: [],
                           _push_activity_entry_to_ftp=lambda e, k: pushed.append((k, e)),
                           _push_upload_stat_to_ftp=lambda *a: stats.append("upload"),
                           _push_category_stat_addition_to_ftp=lambda *a: stats.append("cat"),
                           _push_category_upload_stat_to_ftp=lambda *a: stats.append("catup"),
                           _history_dirty=False)
    FilesCoreMixin._save_history_entry(host, "x.mkv", "/nuevo/x.mkv", "ok", 10,
                                       reassigned=True, old_remote="/viejo//x.mkv")
    kind, entry = pushed[0]
    assert kind == "reasignacion" and entry.get("kind") == "reasignacion"
    assert entry.get("old_remote") == "/viejo/x.mkv"   # "//" normalizado
    assert stats == []   # no suma a rankings ni a tamaño por categoría


def test_subida_de_adelgazamiento_se_marca(tmp_path):
    import threading
    from core.app_files_core import FilesCoreMixin
    pushed = []
    host = SimpleNamespace(config_data={"app_user_name": "Jose"}, _history_lock=threading.Lock(),
                           _history_path=lambda: tmp_path / "h.json", _load_history=lambda: [],
                           _push_activity_entry_to_ftp=lambda e, k: pushed.append(e),
                           _history_dirty=False)
    for slim in (True, False):
        try:
            FilesCoreMixin._save_history_entry(host, "x.mkv", "/s/x.mkv", "ok", 10, slim=slim)
        except AttributeError:
            pass   # estadísticas posteriores: fuera del alcance
    assert pushed[0].get("slim") is True and "slim" not in pushed[1]
