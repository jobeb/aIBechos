"""Tests de la CLI sin GUI (cli.py).

Nada de red: los clientes de identificación (TMDB/OpenLibrary/ComicVine) se
inyectan como dobles vía cli.build_clients. El keyring y la carpeta de datos
se aíslan a un tmp_path, igual que hace tests/test_config.py, para no tocar
ni el config.json ni el llavero reales (ver CLAUDE.md)."""

import json

import pytest

import cli
import config as config_module
from core import appdirs
from core.api_client import MediaInfo


# ── Aislamiento (keyring + carpeta de datos a un temporal) ────────────────────

class _FakeKeyring:
    def __init__(self):
        self._store = {}

    def get_password(self, service, key):
        return self._store.get((service, key))

    def set_password(self, service, key, value):
        self._store[(service, key)] = value

    def delete_password(self, service, key):
        self._store.pop((service, key), None)


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    """Carpeta de datos aislada + keyring en memoria. Pre-crea un config.json
    con las migraciones marcadas como hechas, para que Config() no intente
    migrar credenciales contra el llavero real."""
    fake_kr = _FakeKeyring()
    monkeypatch.setattr(config_module, "keyring", fake_kr)
    monkeypatch.setattr(appdirs, "_base_data_dir", lambda: tmp_path)
    monkeypatch.setattr(appdirs, "_migration_checked", True, raising=False)
    app_dir = tmp_path / appdirs.APP_NAME
    app_dir.mkdir(parents=True, exist_ok=True)
    (app_dir / "config.json").write_text(json.dumps({
        "_keyring_service_migrated": True,
        "_shared_data_migrated": True,
        "_autostart_identity_migrated": True,
        "_kagome_block_migrated": True,
        "ftp_categories": {},
    }), encoding="utf-8")
    return app_dir


# ── Dobles de los clientes de identificación ──────────────────────────────────

class _FakeTMDB:
    api_key = "test-key"

    def set_language(self, lang):
        pass

    def search_multi(self, query, prefer_type="", year=None):
        return [{"id": 603, "media_type": "movie", "title": "The Matrix",
                 "release_date": "1999-03-31"}]

    def build_media_info(self, top, season=None, episode=None):
        return MediaInfo(tmdb_id=603, media_type="movie", title="The Matrix",
                         original_title="The Matrix", year="1999")


class _FakeTMDBSeries:
    api_key = "test-key"

    def search_multi(self, query, prefer_type="", year=None):
        return [{"id": 1396, "media_type": "tv", "name": "Breaking Bad",
                 "first_air_date": "2008-01-20"}]

    def build_media_info(self, top, season=None, episode=None):
        return MediaInfo(tmdb_id=1396, media_type="tv", title="Breaking Bad",
                         original_title="Breaking Bad", year="2008",
                         season=season, episode=episode, episode_title="One Minute")


class _FakeOpenLibrary:
    def search_volumes(self, query):
        return [{"title": "El nombre del viento"}]

    def build_book_info(self, result):
        return MediaInfo(tmdb_id="OL123", media_type="libro",
                         title="El nombre del viento", original_title="The Name of the Wind",
                         year="2007", genre_ids=["ebook"])


def _fake_clients(tmdb=None):
    return {
        "tmdb": tmdb or _FakeTMDB(),
        "openlibrary": _FakeOpenLibrary(),
        "book": None,
        "comicvine": None,
    }


def _run(monkeypatch, argv, clients=None):
    """Ejecuta cli.run(argv) con los clientes mockeados y captura exit code."""
    if clients is not None:
        monkeypatch.setattr(cli, "build_clients", lambda cfg: clients)
    return cli.run(argv)


# ── status ────────────────────────────────────────────────────────────────────

def test_status_json_masks_secrets(data_dir, monkeypatch, capsys):
    # Pon una contraseña FTP en la config aislada: NO debe aparecer su valor.
    from config import Config
    cfg = Config()
    cfg.set("ftp_password", "supersecreto")
    cfg.set("ftp_host", "ftp.example.com")
    cfg.save()

    code = cli.run(["status", "--json"])
    out = capsys.readouterr().out
    assert code == 0
    data = json.loads(out)

    assert data["app"] == "aIBechos"
    assert data["version"]
    assert data["config_exists"] is True
    # El host (no secreto) sí sale; la contraseña jamás.
    assert data["settings"]["ftp_host"] == "ftp.example.com"
    assert data["credentials"]["ftp_password"] == "configurada"
    assert "supersecreto" not in out


def test_status_text_hides_unset_credentials(data_dir, capsys):
    code = cli.run(["status"])
    out = capsys.readouterr().out
    assert code == 0
    assert "aIBechos" in out
    assert "ftp_password: sin configurar" in out


# ── scan ───────────────────────────────────────────────────────────────────────

def test_scan_classifies_and_recurses(data_dir, tmp_path, capsys):
    media = tmp_path / "media"
    (media / "sub").mkdir(parents=True)
    (media / "proces" / "procesados").mkdir(parents=True)
    (media / "Breaking Bad 3x07 One Minute.mkv").write_text("x")
    (media / "sub" / "El nombre del viento.epub").write_text("x")
    (media / "sub" / "Naruto #01.cbz").write_text("x")
    (media / "paquete.zip").write_text("x")
    (media / "notas.txt").write_text("x")           # se ignora (no media)
    (media / "proces" / "procesados" / "viejo.mkv").write_text("x")  # se salta

    code = cli.run(["scan", str(media), "--json"])
    out = capsys.readouterr().out
    assert code == 0
    data = json.loads(out)

    names = {f["name"]: f["type"] for f in data["files"]}
    assert names["Breaking Bad 3x07 One Minute.mkv"] == "video"
    assert names["El nombre del viento.epub"] == "ebook"
    assert names["Naruto #01.cbz"] == "comic"
    assert names["paquete.zip"] == "archivo"
    assert "notas.txt" not in names
    assert "viejo.mkv" not in names                 # procesados/ excluido
    assert data["counts_by_type"]["video"] == 1


def test_scan_no_recursive(data_dir, tmp_path, capsys):
    media = tmp_path / "m"
    (media / "sub").mkdir(parents=True)
    (media / "a.mkv").write_text("x")
    (media / "sub" / "b.mkv").write_text("x")

    cli.run(["scan", str(media), "--no-recursive", "--json"])
    data = json.loads(capsys.readouterr().out)
    assert data["count"] == 1
    assert data["files"][0]["name"] == "a.mkv"


def test_scan_missing_folder_errors(data_dir, tmp_path, capsys):
    code = cli.run(["scan", str(tmp_path / "noexiste"), "--json"])
    data = json.loads(capsys.readouterr().out)
    assert code == 1
    assert "No es una carpeta" in data["error"]


# ── identify ──────────────────────────────────────────────────────────────────

def test_identify_video(data_dir, tmp_path, monkeypatch, capsys):
    f = tmp_path / "The Matrix (1999).mkv"
    f.write_text("x")
    code = _run(monkeypatch, ["identify", str(f), "--json"], clients=_fake_clients())
    data = json.loads(capsys.readouterr().out)
    assert code == 0
    assert data["error"] is None
    assert data["provider"] == "tmdb"
    assert data["media_info"]["title"] == "The Matrix"
    assert data["proposed_name"] == "The Matrix (1999).mkv"


def test_identify_series_uses_tv_template(data_dir, tmp_path, monkeypatch, capsys):
    f = tmp_path / "Breaking Bad 3x07.mkv"
    f.write_text("x")
    code = _run(monkeypatch, ["identify", str(f), "--json"],
                clients=_fake_clients(tmdb=_FakeTMDBSeries()))
    data = json.loads(capsys.readouterr().out)
    assert code == 0
    assert data["media_info"]["media_type"] == "tv"
    # Plantilla tv por defecto: "{serie} {temporada}x{episodio:02d} {titulo}{ext}"
    assert data["proposed_name"] == "Breaking Bad 3x07 One Minute.mkv"


def test_identify_book_via_openlibrary(data_dir, tmp_path, monkeypatch, capsys):
    f = tmp_path / "El nombre del viento.epub"
    f.write_text("x")
    code = _run(monkeypatch, ["identify", str(f), "--json"], clients=_fake_clients())
    data = json.loads(capsys.readouterr().out)
    assert code == 0
    assert data["provider"] == "openlibrary"
    assert data["media_info"]["media_type"] == "libro"
    # Plantilla libro por defecto: "{serie}{ext}"
    assert data["proposed_name"] == "El nombre del viento.epub"


def test_identify_no_tmdb_key_errors(data_dir, tmp_path, monkeypatch, capsys):
    f = tmp_path / "The Matrix (1999).mkv"
    f.write_text("x")

    class _NoKey:
        api_key = ""
        def search_multi(self, *a, **k):   # no debería llamarse
            raise AssertionError("no debe consultar TMDB sin clave")

    clients = _fake_clients()
    clients["tmdb"] = _NoKey()
    code = _run(monkeypatch, ["identify", str(f), "--json"], clients=clients)
    data = json.loads(capsys.readouterr().out)
    assert code == 1
    assert "TMDB API key" in data["error"]


def test_identify_missing_file_errors(data_dir, tmp_path, capsys):
    code = cli.run(["identify", str(tmp_path / "nada.mkv"), "--json"])
    data = json.loads(capsys.readouterr().out)
    assert code == 1
    assert "No es un fichero" in data["error"]


# ── rename ────────────────────────────────────────────────────────────────────

def test_rename_dry_run_does_not_touch_disk(data_dir, tmp_path, monkeypatch, capsys):
    media = tmp_path / "r"
    media.mkdir()
    orig = media / "matrix.1999.1080p.mkv"
    orig.write_text("x")

    code = _run(monkeypatch, ["rename", str(media), "--json"], clients=_fake_clients())
    data = json.loads(capsys.readouterr().out)
    assert code == 0
    assert data["apply"] is False
    assert data["applied"] == 0
    assert orig.exists()                       # nada se renombró
    r = data["renames"][0]
    assert r["action"] == "simulado"
    assert r["new_name"] == "The Matrix (1999).mkv"


def test_rename_apply_renames(data_dir, tmp_path, monkeypatch, capsys):
    media = tmp_path / "r2"
    media.mkdir()
    orig = media / "matrix.1999.1080p.mkv"
    orig.write_text("x")

    code = _run(monkeypatch, ["rename", str(media), "--apply", "--json"],
                clients=_fake_clients())
    data = json.loads(capsys.readouterr().out)
    assert code == 0
    assert data["apply"] is True
    assert data["applied"] == 1
    assert not orig.exists()
    assert (media / "The Matrix (1999).mkv").exists()


# ── queue ──────────────────────────────────────────────────────────────────────

def test_queue_reads_session(data_dir, tmp_path, capsys):
    from core.file_entry import FileEntry

    vid = tmp_path / "Breaking Bad 3x07.mkv"
    vid.write_text("x")
    entry = FileEntry(str(vid))
    entry.new_name = "Breaking Bad 3x07 One Minute.mkv"
    entry.status = "listo"
    (data_dir / "session.json").write_text(
        json.dumps([entry.to_dict()]), encoding="utf-8")

    code = cli.run(["queue", "--json"])
    data = json.loads(capsys.readouterr().out)
    assert code == 0
    assert data["available"] is True
    assert data["count"] == 1
    it = data["items"][0]
    assert it["new_name"] == "Breaking Bad 3x07 One Minute.mkv"
    assert it["status"] == "listo"
    assert data["by_status"]["listo"] == 1


def test_queue_no_session_is_available_but_empty(data_dir, capsys):
    code = cli.run(["queue", "--json"])
    data = json.loads(capsys.readouterr().out)
    assert code == 0
    assert data["available"] is True
    assert data["count"] == 0


# ── el camino CLI no arrastra PySide6 ─────────────────────────────────────────

def test_cli_import_does_not_pull_pyside6():
    """Importar cli (y ejecutar `status`) no debe arrastrar PySide6 ni gui_qt.

    Se hace en un subproceso limpio a propósito: tocar sys.modules dentro del
    propio proceso de pytest (popear PySide6, ya importado por los tests Qt
    anteriores) corrompe el estado nativo de Qt y revienta tests posteriores."""
    import subprocess
    import sys as _sys
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    # `scan` sobre una carpeta temporal vacía: ejercita run()/dispatch/render
    # sin tocar config.json ni el llavero reales (scan no carga Config).
    code = (
        "import sys, tempfile; sys.argv=['x']; "
        "import cli; cli.run(['scan', tempfile.mkdtemp(), '--json']); "
        "bad=[m for m in sys.modules if m.startswith('PySide6') or m.startswith('gui_qt')]; "
        "assert not bad, bad"
    )
    proc = subprocess.run([_sys.executable, "-c", code], cwd=str(root),
                          capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
