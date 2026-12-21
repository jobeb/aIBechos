"""Freno por espacio: ni la app ni la web dejan descargar nada con el disco
de las descargas (datos2) por debajo del mínimo (ver
core/amule_download.py::download_space_ok). La parte web (PHP) se prueba
aparte; aquí la lógica del escritorio."""

import threading

import pytest

import core.amule_download as ad

GB = 1024 ** 3


def _reset_cache():
    with ad._space_cache_lock:
        ad._space_cache.update(ts=0.0, free=None, key=None)


def test_min_free_bytes_default_es_50_gb():
    assert ad.download_min_free_bytes({}) == 50 * GB


def test_min_free_bytes_configurable_y_a_prueba_de_basura():
    assert ad.download_min_free_bytes({"download_min_free_gb": 100}) == 100 * GB
    assert ad.download_min_free_bytes({"download_min_free_gb": "no-numero"}) == 50 * GB
    assert ad.download_min_free_bytes({"download_min_free_gb": -5}) == 50 * GB


@pytest.mark.parametrize("config,esperado", [
    ({"ftp_path_template": "/datos2/series/{serie}/Temporada {temporada:02d}/"}, "/datos2/series"),
    ({"ftp_categories": {"tv": [{"root": "/datos2/series/"}]}}, "/datos2/series"),
    ({"ftp_categories": {"tv": [{"root": "datos2\\series"}]}}, "/datos2/series"),
    ({}, "/datos2"),
])
def test_raiz_del_disco_de_descargas(config, esperado):
    assert ad._download_space_root(config) == esperado


def test_fail_open_sin_servidor_configurado():
    # Sin FTP ni Jellyfin no se puede medir -> NO se bloquea (fail-open).
    _reset_cache()
    ok, free, minb = ad.download_space_ok({"ftp_host": ""})
    assert ok is True and free is None and minb == 50 * GB


class _FakeFtp:
    def __init__(self, free):
        self._free = free
        self.connected = True

    def connect(self, *a, **k):
        return True, ""

    def is_connected(self):
        return self.connected

    def get_free_space(self, path=None):
        return self._free

    def disconnect(self):
        self.connected = False


def _patch_ftp(monkeypatch, free):
    monkeypatch.setattr(ad, "make_client", lambda *_a, **_k: _FakeFtp(free))


def test_bloquea_por_debajo_del_minimo(monkeypatch):
    _reset_cache()
    _patch_ftp(monkeypatch, free=30 * GB)
    cfg = {"ftp_host": "h", "ftp_categories": {"tv": [{"root": "/datos2/series/"}]}}
    ok, free, minb = ad.download_space_ok(cfg)
    assert ok is False and free == 30 * GB and minb == 50 * GB


def test_no_bloquea_con_espacio_de_sobra(monkeypatch):
    _reset_cache()
    _patch_ftp(monkeypatch, free=80 * GB)
    cfg = {"ftp_host": "h", "ftp_categories": {"tv": [{"root": "/datos2/series/"}]}}
    ok, free, _minb = ad.download_space_ok(cfg)
    assert ok is True and free == 80 * GB


def test_cachea_para_no_sondear_cada_vez(monkeypatch):
    _reset_cache()
    llamadas = {"n": 0}

    class _Counting(_FakeFtp):
        def get_free_space(self, path=None):
            llamadas["n"] += 1
            return 30 * GB

    monkeypatch.setattr(ad, "make_client", lambda *_a, **_k: _Counting(30 * GB))
    cfg = {"ftp_host": "h", "ftp_categories": {"tv": [{"root": "/datos2/series/"}]}}
    ad.download_space_ok(cfg)
    ad.download_space_ok(cfg)
    assert llamadas["n"] == 1   # la segunda sale de la caché


def test_auto_download_no_lanza_sin_espacio(monkeypatch):
    # Con el disco por debajo del mínimo, auto_download corta ANTES de tocar
    # aMule y devuelve el marcador LOW_SPACE_REASON (el worker de solicitudes
    # lo trata como espera, no como fallo).
    _reset_cache()
    monkeypatch.setattr(ad, "download_space_ok", lambda _cfg: (False, 20 * GB, 50 * GB))

    def _boom(*_a, **_k):
        raise AssertionError("no debe conectar con aMule sin espacio")

    monkeypatch.setattr(ad, "ec_client_from_config", _boom)
    ok, why, h, name = ad.auto_download({}, threading.Lock(), "Lo que sea 1x01")
    assert ok is False and why == ad.LOW_SPACE_REASON and h == "" and name == ""
