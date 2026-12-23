"""Cortafuegos anti-baneo: si el servidor rechaza las credenciales, se pausan
los siguientes connects (sobre todo los de fondo) para no martillear con la
contraseña mala -- que es lo que hace que el NAS banee la IP por "contraseñas
erróneas", arrastrando también a FileZilla (misma IP). Ver
gui_qt/context.py::_ftp_guard_* y core/ftp_client.py / core/sftp_client.py."""

import threading
import types

from gui_qt.context import AppContext


def _guard():
    # Sin __init__ para no arrancar Qt/Config/TMDB: solo el estado del pestillo.
    g = AppContext.__new__(AppContext)
    g._ftp_auth_block = None
    g._ftp_auth_lock = threading.Lock()
    g.set_status = lambda *a, **k: None
    return g


# ── Estado del pestillo (AppContext) ──

def test_pestillo_arma_pausa_y_se_suelta():
    g = _guard()
    assert g._ftp_guard_preflight() is None        # sin armar: deja conectar
    g._ftp_guard_auth_fail("host")
    assert g._ftp_guard_preflight() is not None     # armado: pausa
    assert g.clear_ftp_auth_block() is True
    assert g._ftp_guard_preflight() is None          # soltado: deja conectar
    assert g.clear_ftp_auth_block() is False         # ya estaba suelto


def test_pestillo_autoexpira_y_permite_un_reintento():
    g = _guard()
    g._ftp_guard_auth_fail("host")
    g._ftp_auth_block["ts"] -= AppContext._AUTH_BLOCK_RETRY_AFTER + 1
    assert g._ftp_guard_preflight() is None          # ventana cumplida -> reintento
    assert g._ftp_auth_block is None                 # y queda suelto


def test_new_ftp_client_cablea_los_ganchos():
    g = _guard()
    g.config = types.SimpleNamespace(get=lambda k, d=None: "ftp")
    c = g.new_ftp_client()
    assert c._preflight == g._ftp_guard_preflight
    assert c._on_auth_fail == g._ftp_guard_auth_fail


# ── Cliente: preflight corta antes de tocar la red ──

def test_ftp_preflight_no_toca_la_red():
    from core.ftp_client import FTPClient
    c = FTPClient()
    c._preflight = lambda: "pausa"
    ok, msg = c.connect("servidor.invalido", 21, "u", "p")
    assert ok is False and msg == "pausa" and c.ftp is None


def test_sftp_preflight_no_abre_socket():
    from core.sftp_client import SFTPClient
    c = SFTPClient()
    c._preflight = lambda: "pausa"
    ok, msg = c.connect("servidor.invalido", 22, "u", "p")
    assert ok is False and msg == "pausa" and c.sftp is None


# ── Cliente: un rechazo de credenciales arma el gancho ──

def test_ftp_530_arma_el_gancho(monkeypatch):
    import ftplib
    from core import ftp_client as fc

    class FakeFTP:
        def __init__(self, *a, **k):
            pass

        def connect(self, *a, **k):
            pass

        def login(self, *a, **k):
            raise ftplib.error_perm("530 Login incorrect.")

    monkeypatch.setattr(fc.ftplib, "FTP", FakeFTP)
    c = fc.FTPClient()
    hit = []
    c._on_auth_fail = lambda host: hit.append(host)
    ok, msg = c.connect("h", 21, "u", "mala")
    assert ok is False
    assert c.auth_failed is True
    assert hit == ["h"]


def test_ftp_error_de_red_no_arma_el_gancho(monkeypatch):
    import ftplib
    from core import ftp_client as fc

    class FakeFTP:
        def __init__(self, *a, **k):
            pass

        def connect(self, *a, **k):
            raise OSError("timed out")

        def login(self, *a, **k):
            pass

    monkeypatch.setattr(fc.ftplib, "FTP", FakeFTP)
    c = fc.FTPClient()
    hit = []
    c._on_auth_fail = lambda host: hit.append(host)
    ok, _ = c.connect("h", 21, "u", "p")
    assert ok is False and c.auth_failed is False and hit == []
