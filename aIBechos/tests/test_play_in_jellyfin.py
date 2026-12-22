"""▶ en Archivos: local si está en disco, stream directo en Jellyfin si ya
está subido (core/app_files_core.py::_play_file). Sin red ni GUI reales."""

import pytest

from core.api_client import MediaInfo
from core.app_files_core import FilesCoreMixin
from core.file_entry import FileEntry


class _Cfg(dict):
    def get(self, key, default=None):
        return dict.get(self, key, default)


class _Host(FilesCoreMixin):
    def __init__(self, cfg):
        self.config_data = _Cfg(cfg)
        self.calls = []

    def after(self, ms, fn):
        fn()

    def _set_status(self, text, color=""):
        self.calls.append(("status", text))


def _entry(tmp_path, status="subido", media_type="tv", season=1, episode=2):
    p = tmp_path / "Serie 1x02.mkv"
    p.write_bytes(b"x")
    e = FileEntry(str(p))
    e.status = status
    e.media_info = MediaInfo(tmdb_id=100, media_type=media_type, title="Serie",
                             original_title="Serie", year="2024", season=season, episode=episode)
    return e


def _host_jellyfin():
    return _Host({"jellyfin_enabled": True, "jellyfin_host": "http://nas:8096/",
                  "jellyfin_api_key": "KEY"})


def test_jellyfin_play_available(tmp_path):
    assert _host_jellyfin()._jellyfin_play_available(_entry(tmp_path)) is True
    h = _host_jellyfin()
    assert h._jellyfin_play_available(_entry(tmp_path, media_type="libro")) is False
    e = _entry(tmp_path)
    e.media_info = None
    assert h._jellyfin_play_available(e) is False
    h_off = _Host({"jellyfin_enabled": False, "jellyfin_host": "http://nas:8096/",
                   "jellyfin_api_key": "KEY"})
    assert h_off._jellyfin_play_available(_entry(tmp_path)) is False
    h_nokey = _Host({"jellyfin_enabled": True, "jellyfin_host": "http://nas:8096/"})
    assert h_nokey._jellyfin_play_available(_entry(tmp_path)) is False


def test_play_subido_va_a_jellyfin(tmp_path, monkeypatch):
    h = _host_jellyfin()
    monkeypatch.setattr(h, "_play_in_jellyfin_worker", lambda e: h.calls.append(("jelly", e)))
    monkeypatch.setattr(h, "_play_local_file", lambda e: h.calls.append(("local", e)))
    h._play_file(_entry(tmp_path, status="subido"))
    assert [c[0] for c in h.calls] == ["status", "jelly"]


def test_play_no_subido_abre_local(tmp_path, monkeypatch):
    h = _host_jellyfin()
    monkeypatch.setattr(h, "_play_in_jellyfin_worker", lambda e: h.calls.append(("jelly", e)))
    monkeypatch.setattr(h, "_play_local_file", lambda e: h.calls.append(("local", e)))
    h._play_file(_entry(tmp_path, status="listo"))
    assert [c[0] for c in h.calls] == ["local"]


def test_worker_serie_abre_ficha_del_capitulo(tmp_path, monkeypatch):
    import core.media_server_refresh as msr
    import webbrowser
    h = _host_jellyfin()
    monkeypatch.setattr(msr, "find_jellyfin_item_by_tmdb_id",
                        lambda host, key, tid, mt: {"id": "SERIE1", "name": "Serie"})
    seen = {}

    def fake_ep(host, key, sid, s, e):
        seen.update(sid=sid, s=s, e=e)
        return "EP9"
    monkeypatch.setattr(msr, "find_jellyfin_episode_id", fake_ep)
    opened = []
    monkeypatch.setattr(webbrowser, "open", lambda url: opened.append(url))
    h._play_in_jellyfin_worker(_entry(tmp_path))
    assert seen == {"sid": "SERIE1", "s": 1, "e": 2}
    assert opened == ["http://nas:8096/web/#/details?id=EP9"]
    assert any(c[0] == "status" and "Jellyfin" in c[1] for c in h.calls)


def test_worker_pelicula_sin_episodio(tmp_path, monkeypatch):
    import core.media_server_refresh as msr
    import webbrowser
    h = _host_jellyfin()
    calls = []
    monkeypatch.setattr(msr, "find_jellyfin_item_by_tmdb_id",
                        lambda host, key, tid, mt: calls.append(mt) or {"id": "PELI1"})
    monkeypatch.setattr(msr, "find_jellyfin_episode_id",
                        lambda *a: (_ for _ in ()).throw(AssertionError("no debe buscar episodio")))
    opened = []
    monkeypatch.setattr(webbrowser, "open", lambda url: opened.append(url))
    h._play_in_jellyfin_worker(_entry(tmp_path, media_type="movie", season=None, episode=None))
    assert calls == ["movie"]
    assert opened == ["http://nas:8096/web/#/details?id=PELI1"]


def test_worker_sin_jellyfin_cae_al_local(tmp_path, monkeypatch):
    import core.media_server_refresh as msr
    h = _host_jellyfin()
    monkeypatch.setattr(msr, "find_jellyfin_item_by_tmdb_id", lambda *a: None)
    monkeypatch.setattr(msr, "request_jellyfin_index", lambda cfg, info: None)
    monkeypatch.setattr(h, "_JELLYFIN_PLAY_WAIT_S", 0.05)
    monkeypatch.setattr(h, "_JELLYFIN_PLAY_POLL_S", 0.01)
    monkeypatch.setattr(h, "_play_local_file", lambda e: h.calls.append(("local", e)))
    h._play_in_jellyfin_worker(_entry(tmp_path))
    assert "local" in [c[0] for c in h.calls]
    assert any(c[0] == "status" and "local" in c[1] for c in h.calls)


def test_worker_sin_jellyfin_ni_local_avisa(tmp_path, monkeypatch):
    import core.media_server_refresh as msr
    h = _host_jellyfin()
    monkeypatch.setattr(msr, "find_jellyfin_item_by_tmdb_id", lambda *a: None)
    monkeypatch.setattr(msr, "request_jellyfin_index", lambda cfg, info: None)
    monkeypatch.setattr(h, "_JELLYFIN_PLAY_WAIT_S", 0.05)
    monkeypatch.setattr(h, "_JELLYFIN_PLAY_POLL_S", 0.01)
    e = _entry(tmp_path)
    e.path = str(tmp_path / "borrado.mkv")
    h._play_in_jellyfin_worker(e)
    assert any(c[0] == "status" and "Jellyfin" in c[1] for c in h.calls)


def test_find_episode_id(monkeypatch):
    import core.media_server_refresh as msr

    class _Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"Items": [{"Id": "A", "ParentIndexNumber": 1, "IndexNumber": 1},
                              {"Id": "B", "ParentIndexNumber": 1, "IndexNumber": 2},
                              {"Id": "C"}]}

    monkeypatch.setattr(msr.requests, "get", lambda *a, **k: _Resp())
    assert msr.find_jellyfin_episode_id("h", "k", "S", 1, 2) == "B"
    assert msr.find_jellyfin_episode_id("h", "k", "S", 3, 1) is None
    assert msr.find_jellyfin_episode_id("", "k", "S", 1, 1) is None


def test_worker_episodio_no_indexado_abre_la_serie(tmp_path, monkeypatch):
    """Recién subido: la SERIE ya está en Jellyfin pero el episodio todavía no.
    Se abre la ficha de la serie (no se cae al local) y se pide reindexar."""
    import core.media_server_refresh as msr
    import webbrowser
    h = _host_jellyfin()
    monkeypatch.setattr(msr, "find_jellyfin_item_by_tmdb_id",
                        lambda host, key, tid, mt: {"id": "SERIE1", "name": "Serie"})
    monkeypatch.setattr(msr, "find_jellyfin_episode_id", lambda *a: None)   # el episodio aún no está
    asked = []
    monkeypatch.setattr(msr, "request_jellyfin_index", lambda cfg, info: asked.append(info.tmdb_id))
    monkeypatch.setattr(h, "_play_local_file", lambda e: h.calls.append(("local", e)))
    opened = []
    monkeypatch.setattr(webbrowser, "open", lambda url: opened.append(url))
    h._play_in_jellyfin_worker(_entry(tmp_path))
    assert opened == ["http://nas:8096/web/#/details?id=SERIE1"]   # la serie, no el local
    assert asked == [100]                                          # se pidió reindexar
    assert "local" not in [c[0] for c in h.calls]
    assert any(c[0] == "status" and "indexa" in c[1] for c in h.calls)


def test_worker_serie_ausente_espera_y_luego_abre_la_serie(tmp_path, monkeypatch):
    """Ni la serie está aún: se pide index, se espera, y en cuanto aparece la
    serie se abre su ficha (aunque el episodio concreto todavía no esté)."""
    import core.media_server_refresh as msr
    import webbrowser
    h = _host_jellyfin()
    items = []
    # La serie aparece al tercer sondeo.
    monkeypatch.setattr(msr, "find_jellyfin_item_by_tmdb_id",
                        lambda *a: items.append(1) or ({"id": "SERIE1"} if len(items) >= 3 else None))
    monkeypatch.setattr(msr, "find_jellyfin_episode_id", lambda *a: None)
    asked = []
    monkeypatch.setattr(msr, "request_jellyfin_index", lambda cfg, info: asked.append(info.tmdb_id))
    monkeypatch.setattr(h, "_JELLYFIN_PLAY_WAIT_S", 5.0)
    monkeypatch.setattr(h, "_JELLYFIN_PLAY_POLL_S", 0.01)
    monkeypatch.setattr(h, "_play_local_file", lambda e: h.calls.append(("local", e)))
    opened = []
    monkeypatch.setattr(webbrowser, "open", lambda url: opened.append(url))
    h._play_in_jellyfin_worker(_entry(tmp_path))
    assert opened == ["http://nas:8096/web/#/details?id=SERIE1"]
    assert "local" not in [c[0] for c in h.calls]
