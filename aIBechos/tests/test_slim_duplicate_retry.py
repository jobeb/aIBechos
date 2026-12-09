"""Ligera de un adelgazamiento pendiente que quedó como "duplicado" (antes
de v2.2.5 no se subía si se llamaba igual que el gordo). Real: "DC Liga de
supermascotas" 2.07 GB bajada el 23/11, "duplicado" para siempre, y el 🪶
siguiente la veía en completados de aMule sin hacer nada. AutoWatcher la
reprocesa una vez por sesión; sin pendiente sigue omitida."""

import time
from unittest.mock import MagicMock

import pytest

import core.auto_watcher as autowatcher_mod
import core.slim_pending as slim_pending_mod
from core.auto_watcher import AutoWatcher
from core.path_key import canon_path
from core.slim_pending import norm_key, pending_for_local_file, save_pending

NAME = "DC.Liga.De.Supermascotas.(2022).(Spanish.English.Subs).HD.1080p.HEVC.10b-AAC.by.Geot.mkv"


@pytest.fixture(autouse=True)
def _isolate_dbs(tmp_path, monkeypatch):
    monkeypatch.setattr(autowatcher_mod, "_processed_db_path", lambda: tmp_path / "ap.json")
    monkeypatch.setattr(slim_pending_mod, "_path", lambda: tmp_path / "sp.json")


def _pending(max_light=10_000):
    return {"media_type": "movie", "key_norm": norm_key("DC Liga de supermascotas"),
            "tmdb_id": 539681, "season": None, "episode": None, "year": "2022",
            "heavy_remote_file": "/datos/pelispeques/DC Liga de supermascotas (2022).mkv",
            "heavy_size": 20_000, "max_light_size": max_light,
            "query": "DC Liga de supermascotas 2022", "added_ts": time.time(), "added_by": "t"}


def _watcher(folder):
    config = MagicMock()
    config.get = lambda k, d=None: d
    return AutoWatcher(str(folder), config, MagicMock(), MagicMock(), on_event=lambda *a: None)


def _light(folder, size=2_000):
    p = folder / NAME
    p.write_bytes(b"x" * size)
    return p


def test_pending_for_local_file_casa_por_titulo_ano_y_peso(tmp_path):
    p = _light(tmp_path)
    save_pending([_pending()])
    assert pending_for_local_file(p) is not None
    save_pending([_pending(max_light=1_000)])   # más pesada que el tope
    assert pending_for_local_file(p) is None


def test_duplicado_con_pendiente_se_reprocesa_una_vez(tmp_path):
    p = _light(tmp_path)
    save_pending([_pending()])
    w = _watcher(tmp_path)
    key = canon_path(str(p))
    w._processed[key] = {"status": "duplicado", "new_name": "x", "ts": time.time()}
    assert w._should_process(key, NAME) is True
    assert key not in w._processed
    # Vuelve a salir duplicado: en esta sesión ya no se insiste.
    w._processed[key] = {"status": "duplicado", "new_name": "x", "ts": time.time()}
    assert w._should_process(key, NAME) is False


def test_duplicado_sin_pendiente_sigue_omitido(tmp_path):
    p = _light(tmp_path)
    w = _watcher(tmp_path)
    key = canon_path(str(p))
    w._processed[key] = {"status": "duplicado", "new_name": "x", "ts": time.time()}
    assert w._should_process(key, NAME) is False
