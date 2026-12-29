"""Reasignar un archivo YA subido: mover/renombrar en el servidor.

Cubre las partes que de verdad tocan el servidor compartido (las de más
riesgo): _move_remote_file (RNFR/RNTO en el mismo disco, con respaldo de
descargar+resubir+borrar entre discos) y _cleanup_empty_remote_dirs (borra
carpetas que quedan vacías sin tocar nunca una raíz de categoría).
"""

import os
import types

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from core.app_files_identify import FilesIdentifyMixin


class _Host(FilesIdentifyMixin):
    """Lo mínimo que usan _move_remote_file / _cleanup_empty_remote_dirs."""

    def __init__(self, categories=None):
        self.config_data = {"ftp_categories": categories or {"tv": [], "movie": [], "libro": []}}

    def after(self, _delay, fn=None, *args):
        if callable(fn):
            fn(*args)

    def _ftp_row_set(self, *a, **k):
        pass

    def _ftp_row_live(self, *a, **k):
        pass


class _FakeFTP:
    """FTP de mentira con un {ruta: tamaño} en memoria."""

    def __init__(self, sizes=None, cross_disk=False):
        self.sizes = dict(sizes or {})
        self.cross_disk = cross_disk   # si True, rename_file falla (otro disco)
        self.renamed = []
        self.deleted = []
        self.removed_dirs = []

    def ensure_remote_dir(self, _d):
        return True, ""

    def rename_file(self, old, new):
        if self.cross_disk:
            return False, "Error FTP: 550 cross-device"
        if old not in self.sizes:
            return False, "no existe"
        self.sizes[new] = self.sizes.pop(old)
        self.renamed.append((old, new))
        return True, new

    def get_remote_size(self, path):
        return self.sizes.get(path)

    def download_file(self, old, local_path, cb=None):
        n = self.sizes.get(old, 0)
        with open(local_path, "wb") as f:
            f.write(b"x" * n)
        if cb:
            cb(n)
        return True, local_path

    def upload_file(self, local_path, remote_dir, cb=None, remote_filename=None, try_resume=False):
        import pathlib
        name = remote_filename or pathlib.Path(local_path).name
        dest = f"{remote_dir.rstrip('/')}/{name}"
        size = pathlib.Path(local_path).stat().st_size
        self.sizes[dest] = size
        if cb:
            cb(size, size, 0.0)
        return True, dest

    def delete_file(self, path):
        self.sizes.pop(path, None)
        self.deleted.append(path)
        return True, path

    # Carpetas (para el limpiado de vacías)
    def list_files_checked(self, d):
        return [p.rsplit("/", 1)[1] for p in self.sizes if p.rsplit("/", 1)[0] == d]

    def list_dirs(self, d):
        subs = set()
        pref = d.rstrip("/") + "/"
        for p in self.sizes:
            if p.startswith(pref):
                rest = p[len(pref):]
                if "/" in rest:
                    subs.add(rest.split("/", 1)[0])
        return sorted(subs)

    def _remove_remote_dir(self, d):
        self.removed_dirs.append(d)


def _entry():
    return types.SimpleNamespace(ftp_status="", ftp_progress=0.0)


def test_move_mismo_disco_usa_rename():
    host = _Host()
    old = "/datos/Peliculas/El jinete (1954)/El jinete (1954).mkv"
    ftp = _FakeFTP({old: 1000})
    ok, new = host._move_remote_file(
        ftp, old, "/datos/Peliculas/El jinete del dragon (2020)",
        "El jinete del dragon (2020).mkv", _entry())
    assert ok
    assert new == "/datos/Peliculas/El jinete del dragon (2020)/El jinete del dragon (2020).mkv"
    assert ftp.renamed == [(old, new)]
    assert ftp.deleted == []            # rename no borra nada
    assert old not in ftp.sizes and new in ftp.sizes


def test_move_entre_discos_descarga_resube_y_borra(tmp_path, monkeypatch):
    # El temporal se escribe en tempfile.gettempdir(); lo redirigimos al tmp del test.
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))
    host = _Host()
    old = "/datos/Peliculas/mal/peli.mkv"
    ftp = _FakeFTP({old: 500}, cross_disk=True)
    ok, new = host._move_remote_file(
        ftp, old, "/datos2/Series/Buena/Temporada 01", "Buena 1x01.mkv", _entry())
    assert ok
    assert new == "/datos2/Series/Buena/Temporada 01/Buena 1x01.mkv"
    assert ftp.renamed == []            # rename falló, fue por descarga+resubida
    assert ftp.deleted == [old]         # el viejo se borra solo tras verificar
    assert new in ftp.sizes and ftp.sizes[new] == 500
    assert not list(tmp_path.glob("aibechos_reassign_*"))   # temporal limpiado


def test_move_entre_discos_no_borra_si_la_copia_queda_incompleta(tmp_path, monkeypatch):
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))
    host = _Host()
    old = "/d1/x/peli.mkv"
    ftp = _FakeFTP({old: 500}, cross_disk=True)

    # La resubida "miente": deja el destino más pequeño que el original.
    def bad_upload(local_path, remote_dir, cb=None, remote_filename=None, try_resume=False):
        dest = f"{remote_dir.rstrip('/')}/{remote_filename}"
        ftp.sizes[dest] = 100
        return True, dest
    ftp.upload_file = bad_upload

    ok, msg = host._move_remote_file(ftp, old, "/d2/y", "peli.mkv", _entry())
    assert not ok
    assert "no se borra el original" in msg
    assert old in ftp.sizes             # el original sigue intacto
    assert ftp.deleted == []


def test_cleanup_borra_vacias_hasta_la_raiz_de_categoria():
    cats = {"movie": [{"root": "/datos/Peliculas"}], "tv": [{"root": "/datos2/Series"}], "libro": []}
    host = _Host(cats)
    # Tras mover el archivo, su temporada y su serie quedan vacías.
    ftp = _FakeFTP({"/datos2/Series/Otra/Temporada 01/otro.mkv": 10})
    host._cleanup_empty_remote_dirs(ftp, "/datos2/Series/Vieja/Temporada 05")
    assert "/datos2/Series/Vieja/Temporada 05" in ftp.removed_dirs
    assert "/datos2/Series/Vieja" in ftp.removed_dirs
    # Nunca la raíz de categoría ni nada por encima.
    assert "/datos2/Series" not in ftp.removed_dirs
    assert "/datos2" not in ftp.removed_dirs


def test_cleanup_no_toca_una_carpeta_con_contenido():
    cats = {"movie": [{"root": "/datos/Peliculas"}], "tv": [], "libro": []}
    host = _Host(cats)
    ftp = _FakeFTP({"/datos/Peliculas/Serie/aun_queda.mkv": 10})
    host._cleanup_empty_remote_dirs(ftp, "/datos/Peliculas/Serie")
    assert ftp.removed_dirs == []
