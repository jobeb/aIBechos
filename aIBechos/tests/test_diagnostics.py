"""core/diagnostics.py -- las comprobaciones de conectividad del panel de
diagnóstico. Puras: reciben callables, nunca lanzan, devuelven DiagResult."""

from core import diagnostics as diag


def test_tmdb_ok_y_fallos():
    assert diag.check_tmdb(lambda q: [{"id": 1}]).status == "ok"
    assert diag.check_tmdb(lambda q: []).status == "fail"   # conecta pero sin resultados

    def _boom(q):
        raise ConnectionError("sin red")
    r = diag.check_tmdb(_boom)
    assert r.status == "fail" and "sin red" in r.detail


def test_ftp_skip_ok_y_fail():
    assert diag.check_ftp(False, "ftp", lambda: (True, "", 0)).status == "skip"
    ok = diag.check_ftp(True, "sftp", lambda: (True, "ok", 5 * 1024 ** 3))
    assert ok.status == "ok" and "GB" in ok.detail and "SFTP" in ok.name
    assert diag.check_ftp(True, "ftp", lambda: (False, "login rechazado", None)).status == "fail"

    def _boom():
        raise OSError("timed out")
    assert diag.check_ftp(True, "ftp", _boom).status == "fail"


def test_media_server_none_es_fallo():
    assert diag.check_media_server("Jellyfin", False, lambda: None).status == "skip"
    assert diag.check_media_server("Jellyfin", True, lambda: None).status == "fail"
    r = diag.check_media_server("Plex", True, lambda: [1, 2, 3])
    assert r.status == "ok" and "3 series" in r.detail


def test_amule_ok_cierra_la_conexion():
    class _Ec:
        def __init__(self): self.closed = False
        def close(self): self.closed = True
    ec = _Ec()
    r = diag.check_amule(True, lambda: ec)
    assert r.status == "ok" and ec.closed is True
    assert diag.check_amule(True, lambda: None).status == "fail"
    assert diag.check_amule(False, lambda: None).status == "skip"


def test_worst_status():
    ok = diag.DiagResult("a", "ok", "")
    fail = diag.DiagResult("b", "fail", "")
    skip = diag.DiagResult("c", "skip", "")
    assert diag.worst_status([ok, skip]) == "ok"
    assert diag.worst_status([ok, fail, skip]) == "fail"
    assert diag.worst_status([skip, skip]) == "skip"
    assert diag.worst_status([]) == "skip"


# ── El mixin que monta los clientes reales ──

import threading

from core.app_diagnostics import DiagnosticsMixin


class _FakeFtp:
    def connect(self, *a):
        return True, "ok"
    def get_free_space(self):
        return 7 * 1024 ** 3
    def disconnect(self):
        pass


class _FakeEc:
    def close(self):
        pass


class _DiagHost(DiagnosticsMixin):
    def __init__(self, cfg):
        self.config_data = cfg
        self.tmdb = type("T", (), {"search_multi": staticmethod(lambda q: [{"id": 1}])})()
        self._amule_ec_lock = threading.Lock()

    def _new_ftp_client(self):
        return _FakeFtp()

    def _downloads_open_ec(self):
        return _FakeEc()

    def after(self, ms, fn):
        fn()   # inline, sin hilo de GUI


def test_mixin_cablea_cada_servicio(monkeypatch):
    import core.media_server_refresh as msr
    monkeypatch.setattr(msr, "get_jellyfin_series", lambda h, k: [1, 2])
    monkeypatch.setattr(msr, "get_plex_series", lambda h, k: None)   # Plex caído
    h = _DiagHost({"ftp_host": "h", "jellyfin_enabled": True, "jellyfin_host": "j",
                   "jellyfin_api_key": "k", "plex_enabled": True, "amule_host": "localhost"})
    assert h._diag_single_tmdb().status == "ok"
    assert h._diag_single_ftp().status == "ok"
    assert h._diag_single_jellyfin().status == "ok"
    assert h._diag_single_plex().status == "fail"
    assert h._diag_single_amule().status == "ok"


def test_mixin_run_diagnostics_informa_de_cada_una(monkeypatch):
    import core.media_server_refresh as msr
    monkeypatch.setattr(msr, "get_jellyfin_series", lambda h, k: [])
    monkeypatch.setattr(msr, "get_plex_series", lambda h, k: [])
    # Thread en línea para un test determinista.
    import core.app_diagnostics as m
    monkeypatch.setattr(m.threading, "Thread",
                        lambda target, daemon=False, name=None: type("T", (), {"start": lambda s: target()})())
    h = _DiagHost({"ftp_host": "", "jellyfin_enabled": False, "plex_enabled": False, "amule_host": ""})
    each, done = [], []
    h._run_diagnostics(on_each=each.append, on_done=done.append)
    assert [r.name for r in each] == ["TMDB", "Servidor (FTP)", "Jellyfin", "Plex", "aMule (EC)"]
    assert len(done) == 1 and len(done[0]) == 5
