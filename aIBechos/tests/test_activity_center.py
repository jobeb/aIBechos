"""Centro de actividad (core/activity_center.py): las filas de alto nivel que
reúnen subidas y autocompletado, y el resumen de una línea."""

import time

from core import activity_center as ac


def test_fmt_countdown():
    assert ac.fmt_countdown(0) == "ya toca"
    assert ac.fmt_countdown(-5) == "ya toca"
    assert ac.fmt_countdown(45) == "45 s"
    assert ac.fmt_countdown(14 * 60) == "14 min"
    assert ac.fmt_countdown(3600 + 3 * 60) == "1 h 03 min"
    assert ac.fmt_countdown("basura") == "ya toca"


def test_episode_label():
    assert ac.episode_label("Dandadan", 2, 5) == "Dandadan 2x05"
    assert ac.episode_label("Dandadan", "2", "5") == "Dandadan 2x05"
    assert ac.episode_label("X", None, None) == "X NonexNone"


def test_subidas():
    rows = ac.build_upload_rows([
        {"label": "cap1.mkv", "status": "subiendo", "progress": 0.45},
        {"label": "cap2.mkv", "status": "en_cola", "progress": 0.0},
    ])
    assert rows[0]["kind"] == ac.UPLOAD
    assert rows[0]["phase"] == "Subiendo"
    assert rows[0]["detail"] == "45%"
    assert rows[0]["progress"] == 0.45
    assert rows[1]["phase"] == "En cola para subir"


def test_descarga_con_porcentaje_de_amule():
    unstuck = {"100": {"2": {"5": {"primary_hash": "AAA", "stuck_tries": 0}}}}
    queue = {"AAA": {"percent": 63.0}}
    rows = ac.build_auto_rows(auto_series={"100"}, series_names={"100": "Dandadan"},
                              retries_map={}, unstuck_map=unstuck,
                              amule_queue=queue, now=time.time())
    assert len(rows) == 1
    assert rows[0]["kind"] == ac.DOWNLOAD
    assert rows[0]["label"] == "Dandadan 2x05"
    assert rows[0]["phase"] == "Descargando"
    assert rows[0]["detail"] == "63%"
    assert abs(rows[0]["progress"] - 0.63) < 1e-6


def test_atascado_probando_alternativa():
    unstuck = {"100": {"2": {"6": {"primary_hash": "P", "alt_hash": "A", "stuck_tries": 2}}}}
    queue = {"A": {"percent": 10.0}}
    rows = ac.build_auto_rows(auto_series={"100"}, series_names={"100": "Dandadan"},
                              retries_map={}, unstuck_map=unstuck,
                              amule_queue=queue, now=time.time())
    assert rows[0]["kind"] == ac.STUCK
    assert "intento 2" in rows[0]["detail"]


def test_descarga_terminada_no_se_muestra_si_la_cola_se_leyo():
    # El hash ya no está en la cola de aMule -> descarga terminada/borrada ->
    # no es actividad en curso.
    unstuck = {"100": {"1": {"1": {"primary_hash": "GONE", "stuck_tries": 0}}}}
    rows = ac.build_auto_rows(auto_series={"100"}, series_names={"100": "S"},
                              retries_map={}, unstuck_map=unstuck,
                              amule_queue={}, now=time.time())
    assert rows == []


def test_sin_poder_leer_amule_la_descarga_se_muestra_sin_porcentaje():
    unstuck = {"100": {"1": {"1": {"primary_hash": "X", "stuck_tries": 0}}}}
    rows = ac.build_auto_rows(auto_series={"100"}, series_names={"100": "S"},
                              retries_map={}, unstuck_map=unstuck,
                              amule_queue=None, now=time.time())
    assert len(rows) == 1
    assert rows[0]["progress"] is None
    assert "sin datos" in rows[0]["detail"]


def test_reintento_con_cuenta_atras():
    now = 1_000_000.0
    # tries=1 -> espera RETRY_BASE_S (30 min); lanzado hace 10 min -> faltan 20.
    retries = {"100": {"3": {"7": {"tries": 1, "ts": now - 10 * 60}}}}
    rows = ac.build_auto_rows(auto_series={"100"}, series_names={"100": "One Piece"},
                              retries_map=retries, unstuck_map={},
                              amule_queue={}, now=now)
    assert rows[0]["kind"] == ac.RETRY
    assert rows[0]["label"] == "One Piece 3x07"
    assert "20 min" in rows[0]["detail"]


def test_reintento_no_duplica_si_ya_esta_descargando():
    now = time.time()
    unstuck = {"100": {"1": {"1": {"primary_hash": "H", "stuck_tries": 0}}}}
    retries = {"100": {"1": {"1": {"tries": 1, "ts": now}}}}
    rows = ac.build_auto_rows(auto_series={"100"}, series_names={"100": "S"},
                              retries_map=retries, unstuck_map=unstuck,
                              amule_queue={"H": {"percent": 5.0}}, now=now)
    # Solo la descarga, no un reintento del mismo episodio.
    assert len(rows) == 1
    assert rows[0]["kind"] == ac.DOWNLOAD


def test_bloqueado_por_doblaje_en_vez_de_reintento():
    now = time.time()
    retries = {"100": {"1": {"5": {"tries": 16, "ts": now - 90 * 24 * 3600}}}}
    rows = ac.build_auto_rows(auto_series={"100"}, series_names={"100": "Los Green"},
                              retries_map=retries, unstuck_map={},
                              amule_queue={}, now=now,
                              blocked_eps={("100", "1", "5")})
    assert rows[0]["kind"] == ac.BLOCKED
    assert rows[0]["label"] == "Los Green 1x05"
    assert "doblaje" in rows[0]["phase"].lower()
    # Y sin bloqueo, el mismo episodio sale como reintento.
    rows2 = ac.build_auto_rows(auto_series={"100"}, series_names={"100": "Los Green"},
                               retries_map=retries, unstuck_map={},
                               amule_queue={}, now=now, blocked_eps=set())
    assert rows2[0]["kind"] == ac.RETRY


def test_muchos_bloqueados_se_colapsan_en_una_fila():
    now = time.time()
    # 6 episodios sin doblaje -> una sola fila resumen, no seis.
    eps = {str(e): {"tries": 16, "ts": 0} for e in range(1, 7)}
    retries = {"100": {"1": eps}}
    blocked = {("100", "1", str(e)) for e in range(1, 7)}
    rows = ac.build_auto_rows(auto_series={"100"}, series_names={"100": "Los Green"},
                              retries_map=retries, unstuck_map={},
                              amule_queue={}, now=now, blocked_eps=blocked)
    assert len(rows) == 1
    assert rows[0]["kind"] == ac.BLOCKED
    assert rows[0]["label"] == "Los Green"
    assert "6 episodios" in rows[0]["detail"]
    assert rows[0]["count"] == 6
    # El resumen cuenta episodios (count), no filas.
    assert "6 esperando doblaje" in ac.summarize(rows, 1)


def test_pocos_reintentos_no_se_colapsan():
    now = time.time()
    retries = {"100": {"1": {"5": {"tries": 1, "ts": now}, "6": {"tries": 1, "ts": now}}}}
    rows = ac.build_auto_rows(auto_series={"100"}, series_names={"100": "S"},
                              retries_map=retries, unstuck_map={},
                              amule_queue={}, now=now)
    assert len(rows) == 2
    assert all(r["kind"] == ac.RETRY for r in rows)


def test_solicitudes_web():
    reqs = [
        {"status": "downloading", "media_type": "tv", "season": 1, "episode": 3,
         "title": "Serie X", "claimed_by": "Efrén"},
        {"status": "pending", "media_type": "movie", "title": "Peli Y", "claimed_by": ""},
        {"status": "done", "title": "ya está"},   # terminada: no se muestra
    ]
    rows = ac.build_request_rows(reqs, me="Jose")
    assert len(rows) == 2
    assert rows[0]["kind"] == ac.REQUEST
    assert rows[0]["label"] == "Serie X 1x03"
    assert "Efrén" in rows[0]["detail"]
    assert rows[1]["label"] == "Peli Y"
    assert rows[1]["detail"] == ""


def test_solicitud_la_tienes_tu():
    reqs = [{"status": "claimed", "media_type": "movie", "title": "Peli", "claimed_by": "Jose"}]
    rows = ac.build_request_rows(reqs, me="Jose")
    assert rows[0]["detail"] == "la tienes tú"


def test_system_rows_colapsan_duplicados():
    items = [
        {"icon": "🔖", "label": "Datos compartidos", "phase": "sync", "detail": ""},
        {"icon": "🔖", "label": "Datos compartidos", "phase": "sync", "detail": ""},
        {"icon": "🔎", "label": "Episodios", "phase": "escaneando", "detail": ""},
    ]
    rows = ac.build_system_rows(items)
    assert len(rows) == 2
    assert all(r["kind"] == ac.SYSTEM for r in rows)
    assert rows[0]["icon"] == "🔖"


def test_resumen():
    rows = [
        {"kind": ac.UPLOAD}, {"kind": ac.DOWNLOAD}, {"kind": ac.STUCK},
        {"kind": ac.RETRY},
    ]
    s = ac.summarize(rows, 3)
    assert "3 serie(s)" in s
    assert "2 descargando" in s
    assert "1 esperando reintento" in s
    assert "1 subiendo" in s


def test_resumen_nada_en_curso():
    s = ac.summarize([], 2)
    assert "2 serie(s)" in s
    assert "nada en curso" in s
