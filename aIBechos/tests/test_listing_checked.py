"""Un listado del árbol que se corta (red caída, timeout) NO se puede leer
como "carpeta vacía": el reescaneo de episodios que faltan lo trataba como
"la serie entera falta en el servidor" y la volvía a bajar completa.

Caso real: Solar Opposites. El servidor es SFTP; la sesión SSH se cayó a
mitad del listado recursivo, list_files (y, por debajo, _attrs) devolvieron
[] igual que para una carpeta vacía de verdad, el reescaneo apuntó 0
episodios presentes y ⚡ autocompletar relanzó la descarga de las 5
temporadas que ya estaban subidas.

list_files_recursive_checked distingue las dos cosas: None si CUALQUIER
listado del árbol falla, [] solo si está vacía de verdad.
"""

import ftplib
import stat as stat_mod

from core.ftp_client import FTPClient
from core.sftp_client import SFTPClient


# --------------------------------------------------------------- SFTP --

class _Attr:
    def __init__(self, filename, es_dir=False):
        self.filename = filename
        self.st_size = 0
        self.st_mode = (stat_mod.S_IFDIR | 0o755) if es_dir else (stat_mod.S_IFREG | 0o644)


class _SftpFalso:
    """FS en memoria; una ruta en *falla_en* revienta el listado (corte)."""
    def __init__(self, falla_en=()):
        self.carpetas = {"/"}
        self.ficheros = {}
        self.falla_en = set(falla_en)

    def listdir_attr(self, path):
        path = path.rstrip("/") or "/"
        if path in self.falla_en:
            raise OSError("se cortó la conexión")   # ni FileNotFoundError ni ENOENT
        if path not in self.carpetas:
            raise FileNotFoundError(path)
        prefijo = path if path.endswith("/") else path + "/"
        salida = []
        for c in self.carpetas:
            if c != path and c.startswith(prefijo) and "/" not in c[len(prefijo):]:
                salida.append(_Attr(c[len(prefijo):], es_dir=True))
        for f in self.ficheros:
            if f.startswith(prefijo) and "/" not in f[len(prefijo):]:
                salida.append(_Attr(f[len(prefijo):]))
        return salida


def _sftp(falla_en=()):
    c = SFTPClient()
    c.sftp = _SftpFalso(falla_en)
    c.sftp.carpetas.update({
        "/s", "/s/Solar", "/s/Solar/T1", "/s/Solar/T2"})
    c.sftp.ficheros.update({
        "/s/Solar/T1/Solar 1x01.mkv": None,
        "/s/Solar/T1/Solar 1x02.mkv": None,
        "/s/Solar/T2/Solar 2x01.mkv": None,
    })
    return c


def test_sftp_arbol_entero_trae_todos_los_ficheros():
    c = _sftp()
    files = c.list_files_recursive_checked("/s/Solar")
    assert sorted(files) == ["Solar 1x01.mkv", "Solar 1x02.mkv", "Solar 2x01.mkv"]


def test_sftp_un_corte_en_una_subcarpeta_devuelve_none_no_cero():
    """La regresión de Solar Opposites: la raíz lista bien pero una
    temporada se corta -> None (no se fía), nunca una lista a medias que
    parezca que faltan episodios."""
    c = _sftp(falla_en={"/s/Solar/T2"})
    assert c.list_files_recursive_checked("/s/Solar") is None


def test_sftp_un_corte_en_la_raiz_devuelve_none():
    c = _sftp(falla_en={"/s/Solar"})
    assert c.list_files_recursive_checked("/s/Solar") is None


def test_sftp_una_carpeta_vacia_de_verdad_es_lista_vacia():
    c = _sftp()
    c.sftp.carpetas.add("/s/Vacia")
    assert c.list_files_recursive_checked("/s/Vacia") == []


# ---------------------------------------------------------------- FTP --

class _FtpFalso:
    """Doble de ftplib.FTP: mlsd() sirve el árbol salvo las rutas de
    *falla_en*, que lanzan un error de transferencia (corte). Sin soporte
    para LIST, para forzar que el fallo de MLSD sea definitivo."""
    def __init__(self, arbol, falla_en=()):
        self.arbol = arbol            # ruta -> [(nombre, es_dir), ...]
        self.falla_en = set(falla_en)

    def mlsd(self, path):
        path = path.rstrip("/") or "/"
        if path in self.falla_en:
            raise ftplib.error_temp("421 se cortó la conexión")
        if path not in self.arbol:
            raise ftplib.error_perm("550 no existe")
        for nombre, es_dir in self.arbol[path]:
            yield nombre, {"type": "dir" if es_dir else "file"}

    def sendcmd(self, _cmd):
        raise ftplib.error_perm("500 sin LIST")   # no hay fallback

    def transfercmd(self, _cmd):
        raise ftplib.error_perm("500 sin LIST")


_ARBOL = {
    "/s/Solar": [("T1", True), ("T2", True)],
    "/s/Solar/T1": [("Solar 1x01.mkv", False), ("Solar 1x02.mkv", False)],
    "/s/Solar/T2": [("Solar 2x01.mkv", False)],
}


def _ftp(falla_en=()):
    c = FTPClient()
    c.ftp = _FtpFalso(_ARBOL, falla_en)
    c.is_connected = lambda: True
    return c


def test_ftp_arbol_entero_trae_todos_los_ficheros():
    files = _ftp().list_files_recursive_checked("/s/Solar")
    assert sorted(files) == ["Solar 1x01.mkv", "Solar 1x02.mkv", "Solar 2x01.mkv"]


def test_ftp_un_corte_en_una_subcarpeta_devuelve_none_no_cero():
    assert _ftp(falla_en={"/s/Solar/T2"}).list_files_recursive_checked("/s/Solar") is None


def test_ftp_una_carpeta_que_no_existe_o_vacia_es_lista_vacia():
    # 550 (no existe / vacía) no es un corte: [] de verdad.
    assert _ftp().list_files_recursive_checked("/s/NoExiste") == []
