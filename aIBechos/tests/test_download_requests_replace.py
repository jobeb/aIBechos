"""Sustituciones pedidas desde la web (flag "replace", ver
core/download_requests.py): el worker del escritorio no debe darlas por
hechas al ver que ya están en el servidor (estaban antes de pedirlas);
solo cuenta una subida posterior al lanzamiento."""

import time
from types import MethodType, SimpleNamespace

import core.app_download_requests as adr
import core.download_requests as dr
from core.app_download_requests import DownloadRequestsMixin as App


def _fake_app():
    app = SimpleNamespace(
        # Todo "ya en el servidor": una solicitud normal sería done al instante.
        _movies_results=[{"tmdb_id": 1, "in_server": True}],
        _missing_ep_results=[],
    )
    app._download_request_check_done_stuck = App._download_request_check_done_stuck
    # El servidor de medios dice "presente"; por defecto el FTP no se puede
    # mirar (None) -> se confía en el servidor de medios, como antes del
    # cruce FTP. Los tests que prueban la ficha fantasma lo sustituyen.
    app._movie_present_on_ftp = lambda title, year: None
    return app


MOVIE = {"tmdb_id": 1, "media_type": "movie", "season": None, "episode": None,
         "title": "Hit Man. Asesino por casualidad", "year": "2024",
         "status": "downloading", "claimed_at": time.time()}
REMOTE = "/datos/peliculas//Hit Man. Asesino por casualidad (2024).mkv"


def test_normal_presente_es_done():
    assert App._download_request_check_done(_fake_app(), dict(MOVIE)) == "done"


def test_sustitucion_sin_lanzar_se_relanza():
    entry = dict(MOVIE, replace=True)
    assert App._download_request_check_done(_fake_app(), entry) == "relaunch"


def test_sustitucion_solo_done_con_subida_nueva(monkeypatch):
    entry = dict(MOVIE, replace=True, replace_since=2000.0)
    hist = [{"status": "ok", "remote": REMOTE, "ts": 1000}]
    monkeypatch.setattr(dr, "load_upload_history", lambda path=None: list(hist))
    assert App._download_request_check_done(_fake_app(), entry) is None
    hist.append({"status": "ok", "remote": REMOTE, "ts": 2500})
    assert App._download_request_check_done(_fake_app(), entry) == "done"


def _cycle_app(data, launched, pushed):
    app = SimpleNamespace(config_data={"download_requests_enabled": True,
                                       "download_requests_max_active": 5},
                          _download_requests_carry={},
                          _download_requests_lost_misses={})
    app._download_requests_remote_path = lambda: "/x/solicitudes.json"
    app._download_requests_user = lambda: "Jose"
    app._download_requests_ftp = lambda: SimpleNamespace(disconnect=lambda: None)
    app._download_requests_server_index = lambda wanted: {}
    app._download_requests_amule_state = lambda needed: (None, [])   # sin aMule
    app._download_requests_amule_reachable = lambda: True   # aMule responde
    app._download_request_check_done = lambda entry, idx=None: None
    # Progreso: métodos reales del mixin (sin aMule no publican nada).
    # MethodType porque van colgados de un SimpleNamespace, no de una
    # instancia del mixin (si no, no les llegaría el self).
    app._download_request_up_key = App._download_request_up_key
    app._download_request_dl_match = App._download_request_dl_match
    app._download_requests_publish_progress = MethodType(
        App._download_requests_publish_progress, app)
    app._download_request_cancel_amule = lambda entry, data=None: True
    app._download_requests_waiting_check_web = lambda: None   # ping a la web (sin red)
    app._download_requests_done_before_launch = MethodType(
        App._download_requests_done_before_launch, app)
    app._download_requests_sweep_ts = 9999999999.0   # barrido apagado salvo test propio

    def _launch(d, rid):
        launched.append(rid)
        return dr.mark_status(d, rid, "downloading", user="Jose"), True
    app._download_request_launch = _launch
    app._download_requests_push = lambda d, path: pushed.append(d) or True
    return app


def test_ciclo_descargas_viejas_no_bloquean_la_cola(monkeypatch):
    """Caso real: 5 descargas propias sin fuentes desde hace horas
    ocupaban los 5 huecos y nada nuevo se lanzaba (Unabomber en espera)."""
    import core.shared_data as sd
    old = time.time() - 5 * 3600
    data = {f"viejo{i}": {"tmdb_id": i, "media_type": "tv", "season": 1,
                          "episode": i, "title": "Serie", "status": "downloading",
                          "claimed_by": "Jose", "claimed_at": old,
                          "requested_at": old, "attempts": 0}
            for i in range(5)}
    data["nuevo"] = {"tmdb_id": 99, "media_type": "movie", "title": "Unabomber",
                     "status": "pending", "claimed_by": "", "claimed_at": 0,
                     "requested_at": time.time(), "attempts": 0}
    monkeypatch.setattr(sd, "read_shared_json", lambda ftp, path, kind: (dict(data), False))
    launched, pushed = [], []
    App._download_requests_cycle(_cycle_app(data, launched, pushed))
    assert launched == ["nuevo"], "lo nuevo se lanza; lo viejo sigue en aMule sin relanzarse"
    final = pushed[-1]
    assert all(final[f"viejo{i}"]["status"] == "downloading" for i in range(5))
    assert all(final[f"viejo{i}"]["attempts"] == 0 for i in range(5))


def test_ciclo_respeta_tope_con_descargas_recientes(monkeypatch):
    import core.shared_data as sd
    now = time.time()
    data = {f"r{i}": {"tmdb_id": i, "media_type": "movie", "title": "P",
                      "status": "downloading", "claimed_by": "Jose",
                      "claimed_at": now - 60, "requested_at": now - 60, "attempts": 0}
            for i in range(5)}
    data["nuevo"] = {"tmdb_id": 99, "media_type": "movie", "title": "U",
                     "status": "pending", "claimed_by": "", "claimed_at": 0,
                     "requested_at": now, "attempts": 0}
    monkeypatch.setattr(sd, "read_shared_json", lambda ftp, path, kind: (dict(data), False))
    launched, pushed = [], []
    App._download_requests_cycle(_cycle_app(data, launched, pushed))
    assert launched == [], "con 5 recientes el tope sigue mandando"


def test_ciclo_avisa_a_la_web_al_completar(monkeypatch):
    """Al marcar algo como done (y subir la cola) se avisa a la web para
    que mande la notificación push; sin done, no se avisa."""
    import core.shared_data as sd
    now = time.time()
    data = {"r1": {"tmdb_id": 1, "media_type": "movie", "title": "P",
                   "status": "downloading", "claimed_by": "Jose",
                   "claimed_at": now - 60, "requested_at": now - 60, "attempts": 0}}
    monkeypatch.setattr(sd, "read_shared_json", lambda ftp, path, kind: (dict(data), False))
    launched, pushed = [], []
    app = _cycle_app(data, launched, pushed)
    avisos = []
    app._download_requests_notify_web = lambda: avisos.append(1)
    app._download_request_check_done = lambda entry, idx=None: "done"
    App._download_requests_cycle(app)
    assert pushed and pushed[-1]["r1"]["status"] == "done"
    assert avisos == [1]
    avisos.clear()
    app._download_request_check_done = lambda entry, idx=None: None
    App._download_requests_cycle(app)
    assert avisos == [], "sin nada completado no se molesta a la web"


def test_url_web_es_configuracion_de_servidor():
    from core.server_config import SHARED_CONFIG_KEYS
    from config import DEFAULTS
    assert "solicitudes_web_url" in SHARED_CONFIG_KEYS
    assert DEFAULTS["solicitudes_web_url"] == "https://aibechos.fordema.es/"


def test_ciclo_libera_lo_que_ya_no_esta_en_amule(monkeypatch):
    """Una descarga propia que ya no está en aMule ni terminó vuelve a
    pendiente (y se relanza tras la espera de reintento, ver
    retry_wait); si aMule no responde, no se toca."""
    import core.shared_data as sd
    now = time.time()
    data = {"obs": {"tmdb_id": 1339713, "media_type": "movie", "title": "Obsession", "year": "2026",
                    "status": "downloading", "claimed_by": "Jose",
                    "claimed_at": now - 3 * 86400, "requested_at": now - 3 * 86400, "attempts": 0}}
    monkeypatch.setattr(sd, "read_shared_json", lambda ftp, path, kind: (dict(data), False))
    launched, pushed = [], []
    app = _cycle_app(data, launched, pushed)
    app._download_requests_notify_web = lambda: None
    app._download_requests_amule_state = lambda needed: ([{"hash_hex": "x", "name": "Otra.mkv"}], [])
    # Una lectura sin ella no basta (podía ser una lectura a medias de
    # aMule): hacen falta LOST_CONFIRM_READS seguidas.
    for _ in range(dr.LOST_CONFIRM_READS - 1):
        App._download_requests_cycle(app)
        assert all(p["obs"]["status"] == "downloading" for p in pushed), "aún no"
    App._download_requests_cycle(app)
    assert pushed[-1]["obs"]["status"] == "pending", "liberada"
    assert pushed[-1]["obs"]["attempts"] == 1
    assert launched == [], "no se relanza al momento: espera su retry_wait"
    # Pasada la espera, sí se relanza.
    data = {"obs": dict(pushed[-1]["obs"], updated_at=now - dr.retry_wait(pushed[-1]["obs"]) - 1)}
    monkeypatch.setattr(sd, "read_shared_json", lambda ftp, path, kind: (dict(data), False))
    App._download_requests_cycle(app)
    assert "obs" in launched
    # aMule sin responder: no se decide nada
    data = {"obs": dict(data["obs"], status="downloading", claimed_by="Jose",
                        claimed_at=now - 3 * 86400, attempts=0)}
    monkeypatch.setattr(sd, "read_shared_json", lambda ftp, path, kind: (dict(data), False))
    launched.clear(); pushed.clear()
    app._download_requests_amule_state = lambda needed: (None, [])
    App._download_requests_cycle(app)
    assert launched == [] and (not pushed or pushed[-1]["obs"]["status"] == "downloading")


def test_ciclo_quita_de_amule_lo_cancelado_en_la_web(monkeypatch):
    """Cancelada desde la web con este PC descargándola: se quita de
    aMule y se marca cancel_done (sin relanzar nada); si aMule no
    responde, se reintenta en el siguiente ciclo."""
    import core.shared_data as sd
    now = time.time()
    data = {"c": {"tmdb_id": 5, "media_type": "movie", "title": "Peli", "status": "cancelled",
                  "cancelled_by": "Efren", "claimed_by": "Jose", "cancel_done": False,
                  "amule_hashes": ["aa"], "claimed_at": now, "requested_at": now, "updated_at": now,
                  "attempts": 0}}
    monkeypatch.setattr(sd, "read_shared_json", lambda ftp, path, kind: (dict(data), False))
    launched, pushed, cancelled = [], [], []
    app = _cycle_app(data, launched, pushed)
    app._download_request_cancel_amule = lambda entry, data=None: False   # aMule caído
    App._download_requests_cycle(app)
    assert launched == [] and not pushed
    app._download_request_cancel_amule = lambda entry, data=None: cancelled.append(entry["amule_hashes"]) or True
    App._download_requests_cycle(app)
    assert cancelled == [["aa"]] and launched == []
    assert pushed[-1]["c"]["status"] == "cancelled" and pushed[-1]["c"]["cancel_done"] is True


def test_carry_sobrevive_si_push_falla(monkeypatch):
    """El carry (cambios sin subir) solo se vacía tras un push OK: si el
    push final falla, el done sigue en carry para el siguiente ciclo."""
    import core.shared_data as sd
    now = time.time()
    data = {"r1": {"tmdb_id": 1, "media_type": "movie", "title": "P",
                   "status": "downloading", "claimed_by": "Jose",
                   "claimed_at": now - 60, "requested_at": now - 60, "attempts": 0}}
    monkeypatch.setattr(sd, "read_shared_json", lambda ftp, path, kind: (dict(data), False))
    launched, pushed = [], []
    app = _cycle_app(data, launched, pushed)
    app._download_request_check_done = lambda entry, idx=None: "done"
    app._download_requests_notify_web = lambda: None
    app._download_requests_push = lambda d, path: pushed.append(d) or False
    App._download_requests_cycle(app)
    carry = getattr(app, "_download_requests_carry", {})
    assert carry.get("r1", {}).get("status") == "done", "el done debe sobrevivir en carry"
    app._download_requests_push = lambda d, path: pushed.append(d) or True
    App._download_requests_cycle(app)
    assert getattr(app, "_download_requests_carry", None) == {}
    assert pushed[-1]["r1"]["status"] == "done"


def test_ciclo_avisa_a_la_web_al_fallar(monkeypatch):
    """Al agotar los intentos (failed) también se avisa a la web para
    que mande el push; no solo al completar."""
    import core.shared_data as sd
    now = time.time()
    data = {"r1": {"tmdb_id": 1, "media_type": "movie", "title": "P",
                   "status": "downloading", "claimed_by": "Jose",
                   "claimed_at": now - 3 * 86400, "requested_at": now - 3 * 86400,
                   "attempts": dr.MAX_ATTEMPTS - 1}}
    monkeypatch.setattr(sd, "read_shared_json", lambda ftp, path, kind: (dict(data), False))
    launched, pushed = [], []
    app = _cycle_app(data, launched, pushed)
    app._download_requests_amule_state = lambda needed: ([{"hash_hex": "x", "name": "Otra.mkv"}], [])
    avisos = []
    app._download_requests_notify_web = lambda: avisos.append(1)
    for _ in range(dr.LOST_CONFIRM_READS):
        App._download_requests_cycle(app)
    assert pushed and pushed[-1]["r1"]["status"] == "failed"
    assert avisos == [1]


def test_ciclo_no_da_done_mientras_sube(monkeypatch):
    """El parcial en el servidor puede parecer 'ya está' (indexado a
    medias) mientras AutoWatcher lo sube: si hay subida en curso de lo
    pedido, el ciclo no marca done aunque check_done lo diga."""
    import core.shared_data as sd
    from core import upload_progress as up
    now = time.time()
    data = {"r1": {"tmdb_id": 1, "media_type": "movie", "title": "P",
                   "status": "downloading", "claimed_by": "Jose",
                   "claimed_at": now - 60, "requested_at": now - 60, "attempts": 0}}
    monkeypatch.setattr(sd, "read_shared_json", lambda ftp, path, kind: (dict(data), False))
    launched, pushed = [], []
    app = _cycle_app(data, launched, pushed)
    app._download_request_check_done = lambda entry, idx=None: "done"
    app._download_requests_notify_web = lambda: None
    up.report("movie", 1, None, None, 0.5)
    try:
        App._download_requests_cycle(app)
    finally:
        up.discard("movie", 1, None, None)
    assert pushed, "debe subir el up_percent aunque no haya done"
    assert pushed[-1]["r1"]["status"] == "downloading"
    assert pushed[-1]["r1"]["up_percent"] == 50


def test_publish_conserva_ultimo_porcentaje_sin_dato():
    """Sin cola de aMule ni subida en curso no se limpia el último %
    (la web lo sigue enseñando hasta que haya dato fresco)."""
    app = _cycle_app({}, [], [])
    data = {"r1": {"tmdb_id": 1, "media_type": "movie", "title": "P",
                   "status": "downloading", "claimed_by": "Jose",
                   "dl_percent": 63}}
    nd, changed = App._download_requests_publish_progress(app, data, ["r1"], [])
    assert not changed and nd["r1"]["dl_percent"] == 63


def test_ciclo_quita_de_amule_al_marcar_done(monkeypatch):
    """Al darse por hecha (llegó por otra vía), su descarga se quita de
    aMule en el mismo ciclo para que no termine días después (caso
    real: Andrómeda, completando en aMule lo ya subido a mano)."""
    import core.shared_data as sd
    now = time.time()
    data = {"r1": {"tmdb_id": 1, "media_type": "movie", "title": "P",
                   "status": "downloading", "claimed_by": "Jose",
                   "amule_hashes": ["aa"],
                   "claimed_at": now - 60, "requested_at": now - 60, "attempts": 0}}
    monkeypatch.setattr(sd, "read_shared_json", lambda ftp, path, kind: (dict(data), False))
    launched, pushed, quitadas = [], [], []
    app = _cycle_app(data, launched, pushed)
    app._download_request_check_done = lambda entry, idx=None: "done"
    app._download_requests_notify_web = lambda: None
    app._download_request_cancel_amule = lambda entry, data=None: quitadas.append(entry.get("amule_hashes")) or True
    App._download_requests_cycle(app)
    assert pushed and pushed[-1]["r1"]["status"] == "done"
    assert quitadas == [["aa"]]


def test_sweep_quita_huerfanas_finales(monkeypatch):
    """Barrido: solo hashes exactos de solicitudes finales que sigan en
    la cola; respeta el throttle horario."""
    import threading
    import core.app_download_requests as mod
    app = _cycle_app({}, [], [])
    app.config_data = {}
    app._amule_ec_lock = threading.Lock()
    app._download_requests_sweep_ts = 0.0
    cancelled = []

    class FakeEC:
        def __init__(self, **kw):
            pass

        def connect(self):
            pass

        def cancel_download(self, h):
            cancelled.append(h)
            return True, "ok"

        def close(self):
            pass

    monkeypatch.setattr(mod, "EcClient", FakeEC)
    data = {
        "done": {"status": "done", "amule_hashes": ["aa", "bb"]},
        "failed": {"status": "failed", "amule_hashes": ["cc"]},
        "down": {"status": "downloading", "claimed_by": "Jose", "amule_hashes": ["dd"]},
    }
    queue = [{"hash_hex": "aa"}, {"hash_hex": "cc"}, {"hash_hex": "dd"}, {"hash_hex": "zz"}]
    App._download_requests_sweep_finished(app, data, queue)
    # "failed" no: lo que falló en otro PC puede estar bajando bien aquí
    # (real: Andrómeda, 24 capítulos borrados de este aMule).
    assert sorted(cancelled) == ["aa"]
    # Segunda llamada seguida: throttle, sin más conexiones.
    cancelled.clear()
    App._download_requests_sweep_finished(app, data, queue)
    assert cancelled == []


def test_ciclo_fallida_reciente_que_ya_esta_pasa_a_done(monkeypatch):
    """Real: "Sin piedad" se dio por fallida a las 08:25 y se subió a las
    08:43; la web la siguió enseñando "Fallida". Cualquier equipo al día
    cierra una "failed" reciente que ya está en el servidor, la reclamara
    quien la reclamara (ver failed_to_recheck): si el dueño está apagado o
    en versión vieja, la solicitud se quedaba "Fallida" para siempre (caso
    Better Call Saul T1)."""
    import core.shared_data as sd
    now = time.time()
    data = {"r1": {"tmdb_id": 1, "media_type": "movie", "title": "Sin piedad",
                   "status": "failed", "claimed_by": "Jose", "claimed_at": now - 7200,
                   "requested_at": now - 9000, "updated_at": now - 3600, "attempts": 5,
                   "last_error": "ya en completados de aMule (no se vuelve a bajar)"},
            "r2": {"tmdb_id": 2, "media_type": "movie", "title": "Otra",
                   "status": "failed", "claimed_by": "Efren", "claimed_at": now - 7200,
                   "requested_at": now - 9000, "updated_at": now - 3600, "attempts": 5}}
    monkeypatch.setattr(sd, "read_shared_json", lambda ftp, path, kind: (dict(data), False))
    launched, pushed = [], []
    app = _cycle_app(data, launched, pushed)
    app._download_requests_notify_web = lambda: None
    app._download_request_check_done = lambda entry, idx=None: "done"
    App._download_requests_cycle(app)
    assert pushed[-1]["r1"]["status"] == "done"
    assert pushed[-1]["r1"]["last_error"] == ""
    assert pushed[-1]["r2"]["status"] == "done", "la de otro equipo también, si ya está"


def test_peli_con_fila_atrasada_mira_el_historial(monkeypatch):
    """La fila de Películas dice que no está (caché vieja) pero este PC la
    subió: done (real: "Sin piedad")."""
    app = _fake_app()
    app._movies_results = [{"tmdb_id": 1, "in_server": False}]
    monkeypatch.setattr(dr, "load_upload_history", lambda path=None: [])
    assert App._download_request_check_done(app, dict(MOVIE)) is None
    monkeypatch.setattr(dr, "load_upload_history",
                        lambda path=None: [{"status": "ok", "remote": REMOTE, "ts": 1000}])
    assert App._download_request_check_done(app, dict(MOVIE)) == "done"


def test_ciclo_sin_amule_no_reclama(monkeypatch):
    """Caso real: un PC con el aMule cerrado reclamaba todo lo pendiente y
    lo soltaba con intento gastado hasta dejarlo "Fallida" (MOURINHO, El
    más grande). Sin aMule no se reclama nada."""
    import core.shared_data as sd
    data = {"p": {"tmdb_id": 1, "media_type": "movie", "title": "Hope",
                  "status": "pending", "claimed_by": "", "claimed_at": 0,
                  "requested_at": time.time(), "attempts": 0}}
    monkeypatch.setattr(sd, "read_shared_json", lambda ftp, path, kind: (dict(data), False))
    launched, pushed = [], []
    app = _cycle_app(data, launched, pushed)
    app._download_requests_amule_reachable = lambda: False
    notes = []
    app._AMULE_WARN_EVERY = App._AMULE_WARN_EVERY
    app._download_requests_amule_warn_ts = 0.0
    app._send_notification = lambda title, msg: notes.append(msg)
    app._download_requests_warn_amule_down = MethodType(
        App._download_requests_warn_amule_down, app)
    App._download_requests_cycle(app)
    App._download_requests_cycle(app)
    assert launched == []
    assert len(notes) == 1, "avisa una vez, no en cada ciclo"
    assert "1 solicitud esperando" in notes[0]
    assert not pushed or pushed[-1]["p"]["status"] == "pending"


def test_ciclo_amule_caido_al_lanzar_suelta_sin_gastar_intento(monkeypatch):
    """aMule responde al sondeo pero se cae al lanzar: la primera vuelve a
    pendiente sin gastar intento y las demás se sueltan sin buscarlas."""
    import core.shared_data as sd
    now = time.time()
    data = {f"r{i}": {"tmdb_id": i, "media_type": "movie", "title": f"P{i}",
                      "status": "pending", "claimed_by": "", "claimed_at": 0,
                      "requested_at": now + i, "attempts": 0}
            for i in range(3)}
    monkeypatch.setattr(sd, "read_shared_json", lambda ftp, path, kind: (dict(data), False))
    launched, pushed = [], []
    app = _cycle_app(data, launched, pushed)

    def _launch(d, rid):
        launched.append(rid)
        return dr.unclaim(d, rid, user="Jose", error=dr.AMULE_UNAVAILABLE), False
    app._download_request_launch = _launch
    App._download_requests_cycle(app)
    assert launched == ["r0"], "tras el primer fallo de aMule no se busca nada más"
    final = pushed[-1]
    for i in range(3):
        assert final[f"r{i}"]["status"] == "pending"
        assert final[f"r{i}"]["claimed_by"] == ""
        assert final[f"r{i}"]["attempts"] == 0


def test_launch_amule_no_disponible_no_gasta_intento():
    """_download_request_launch real: con "aMule no disponible" no prueba
    el resto de capítulos y suelta sin intento gastado."""
    now = time.time()
    data = {"s": {"tmdb_id": 7, "media_type": "tv", "season": 1, "episode": None,
                  "title": "MOURINHO", "year": "2026", "status": "claimed",
                  "claimed_by": "Jose", "claimed_at": now, "requested_at": now,
                  "attempts": 2}}
    calls = []
    app = SimpleNamespace(config_data={}, _missing_ep_results=[
        {"tmdb_id": 7, "missing": {"1": [1, 2, 3]}}])
    app._download_requests_user = lambda: "Jose"
    app._download_request_canonical = lambda entry: ("MOURINHO", "2026")
    app._series_prefers_castellano = lambda name: False
    app._typical_size_for_series = lambda name, season=None: None
    app._DOWNLOAD_REQUESTS_EXPAND_CAP = 50
    app._download_request_targets = MethodType(App._download_request_targets, app)

    def _dl(query, **kw):
        calls.append(query)
        return False, "aMule no disponible", ""
    app._auto_amule_download_series = _dl
    nd, launched = App._download_request_launch(app, data, "s")
    assert launched is False
    assert len(calls) == 1
    assert nd["s"]["status"] == "pending"
    assert nd["s"]["attempts"] == 2
    assert nd["s"]["last_error"] == "aMule no disponible"


def test_ciclo_no_lanza_lo_recien_reclamado_que_ya_esta_en_el_servidor(monkeypatch):
    """Caso real: La Odisea pedida el 20/11 con la peli subida el 17. Lo
    recién reclamado no pasaba por check_done (solo lo de ciclos
    anteriores): se descargaba en aMule y días después llegaba como
    "Omitido: ya existe en el servidor". Ahora se completa sin lanzar;
    lo que falta de verdad se sigue lanzando."""
    import core.shared_data as sd
    now = time.time()
    data = {"odisea": {"tmdb_id": 1, "media_type": "movie", "title": "La Odisea",
                       "status": "pending", "claimed_by": "", "claimed_at": 0,
                       "requested_at": now, "attempts": 0},
            "falta": {"tmdb_id": 2, "media_type": "movie", "title": "Otra",
                      "status": "pending", "claimed_by": "", "claimed_at": 0,
                      "requested_at": now, "attempts": 0}}
    monkeypatch.setattr(sd, "read_shared_json", lambda ftp, path, kind: (dict(data), False))
    launched, pushed = [], []
    app = _cycle_app(data, launched, pushed)
    avisos = []
    app._download_requests_notify_web = lambda: avisos.append(1)
    vistos = []
    app._download_requests_server_index = lambda wanted: vistos.append(set(wanted)) or {"movies": {1}}
    app._download_request_check_done = (
        lambda entry, idx=None: "done" if entry.get("tmdb_id") in (idx or {}).get("movies", ()) else None)
    App._download_requests_cycle(app)
    assert launched == ["falta"]
    assert {1, 2} in vistos, "se mira el servidor para lo recién reclamado"
    assert pushed[-1]["odisea"]["status"] == "done"
    assert pushed[-1]["falta"]["status"] == "downloading"
    assert avisos == [1], "la web avisa de la completada"


def test_sustitucion_recien_reclamada_se_lanza_aunque_ya_este(monkeypatch):
    """Una sustitución ya estaba en el servidor por definición: no se da
    por completada antes de descargar la copia nueva."""
    import core.shared_data as sd
    now = time.time()
    data = {"carrie": {"tmdb_id": 7, "media_type": "movie", "title": "Carrie",
                       "status": "pending", "claimed_by": "", "claimed_at": 0,
                       "requested_at": now, "attempts": 0, "replace": True}}
    assert dr.is_replacement(data["carrie"])
    monkeypatch.setattr(sd, "read_shared_json", lambda ftp, path, kind: (dict(data), False))
    launched, pushed = [], []
    app = _cycle_app(data, launched, pushed)
    app._download_requests_notify_web = lambda: None
    app._download_requests_server_index = lambda wanted: {"movies": {7}}
    app._download_request_check_done = lambda entry, idx=None: "done"
    App._download_requests_cycle(app)
    assert launched == ["carrie"]


def test_indice_servidor_casa_por_carpeta_si_jellyfin_identifico_mal(monkeypatch):
    """Real: Jellyfin tenía la carpeta "Veneno" (2020) como "Suave Veneno"
    (otro tmdb_id y nombre). Por tmdb y por nombre no casa; por carpeta,
    sí, y la solicitud de Veneno 1x01 se da por cumplida."""
    from core import media_server_refresh as msr
    monkeypatch.setattr(msr, "get_jellyfin_series", lambda h, k: [
        {"id": "a", "name": "Suave Veneno", "tmdb_id": 58531, "folder_name": "Suave Veneno"},
        {"id": "b", "name": "Suave Veneno", "tmdb_id": 58531, "folder_name": "Veneno"}])
    monkeypatch.setattr(msr, "get_jellyfin_episodes",
                        lambda h, k, sid: [(1, e) for e in range(1, 9)] if sid == "b" else [(1, 1)])
    app = SimpleNamespace(config_data={"jellyfin_host": "http://j", "jellyfin_api_key": "k"})
    idx = App._download_requests_server_index(
        app, {100834: {"media_type": "tv", "title": "Veneno", "year": "2020"},
              58531: {"media_type": "tv", "title": "Suave Veneno", "year": "1999"}})
    assert idx["series"][100834] == {(1, e) for e in range(1, 9)}
    assert idx["series"][58531] == {(1, 1)}, "el tmdb exacto sigue mandando"


def test_ciclo_avisa_a_la_web_aunque_no_haya_presolicitadas(monkeypatch):
    """La pasada horaria de la web también pide los capítulos de las
    series seguidas (⚡ Seguir serie): el aviso va siempre, no solo con
    alguna presolicitada en la cola."""
    import core.shared_data as sd
    data = {"r1": {"tmdb_id": 1, "media_type": "movie", "title": "P", "status": "done",
                   "claimed_by": "Jose", "requested_at": time.time(), "attempts": 0}}
    monkeypatch.setattr(sd, "read_shared_json", lambda ftp, path, kind: (dict(data), False))
    launched, pushed = [], []
    app = _cycle_app(data, launched, pushed)
    avisos = []
    app._download_requests_waiting_check_web = lambda: avisos.append(1)
    App._download_requests_cycle(app)
    assert avisos == [1]


def test_ciclo_reaparece_en_amule_reinicia_la_cuenta(monkeypatch):
    """Si entre lecturas la descarga vuelve a verse en aMule, las faltas
    anteriores no cuentan: solo LOST_CONFIRM_READS SEGUIDAS la liberan."""
    import core.shared_data as sd
    now = time.time()
    data = {"r1": {"tmdb_id": 1, "media_type": "movie", "title": "P", "amule_hashes": ["aa"],
                   "status": "downloading", "claimed_by": "Jose",
                   "claimed_at": now - 3600, "requested_at": now - 3600, "attempts": 0}}
    monkeypatch.setattr(sd, "read_shared_json", lambda ftp, path, kind: (dict(data), False))
    launched, pushed = [], []
    app = _cycle_app(data, launched, pushed)
    app._download_requests_notify_web = lambda: None
    vacia = lambda needed: ([{"hash_hex": "x", "name": "Otra.mkv"}], [])
    con_ella = lambda needed: ([{"hash_hex": "aa", "name": "P.mkv"}], [])
    for estado in [vacia] * (dr.LOST_CONFIRM_READS - 1) + [con_ella] + [vacia] * (dr.LOST_CONFIRM_READS - 1):
        app._download_requests_amule_state = estado
        App._download_requests_cycle(app)
    assert all(p["r1"]["status"] == "downloading" for p in pushed)


# --- Verificación en FTP antes de dar una peli por hecha (caso Dune Parte
# dos: Jellyfin/Plex la daban presente sin estar el archivo en el FTP) ---

def test_peli_fantasma_en_servidor_de_medios_no_es_done(monkeypatch):
    """El servidor de medios la da presente pero el FTP confirma que NO
    está: no se cierra sin descargar (sigue pendiente)."""
    monkeypatch.setattr(dr, "load_upload_history", lambda path=None: [])
    app = _fake_app()
    app._movie_present_on_ftp = lambda title, year: False   # FTP: no está
    entry = dict(MOVIE, status="pending", claimed_at=0)
    assert App._download_request_check_done(app, entry) is None


def test_peli_confirmada_en_ftp_si_es_done():
    """Servidor de medios la da presente y el FTP lo confirma -> done."""
    app = _fake_app()
    app._movie_present_on_ftp = lambda title, year: True
    assert App._download_request_check_done(app, dict(MOVIE)) == "done"


def _reset_movie_cache():
    with adr._movie_ftp_cache_lock:
        adr._movie_ftp_cache.update(ts=0.0, key=None, listings=None)


def _movie_app(roots, listings):
    """App mínima para _movie_present_on_ftp. *listings*: {root: [nombres]
    | None} que devuelve el FTP falso, o None entero para 'sin conexión'."""
    _reset_movie_cache()
    app = SimpleNamespace(config_data={
        "ftp_categories": {"movie": [{"root": r} for r in roots]},
        "ftp_host": "h", "ftp_port": 22})
    if listings is None:
        app._download_requests_ftp = lambda: None
    else:
        app._download_requests_ftp = lambda: SimpleNamespace(
            list_files_checked=lambda path: listings.get(path),
            disconnect=lambda: None)
    for m in ("_movie_roots", "_movie_ftp_listings", "_movie_present_on_ftp"):
        setattr(app, m, MethodType(getattr(App, m), app))
    return app


ROOT = "/datos/peliculas/"


def test_movie_present_on_ftp_encuentra_el_archivo():
    app = _movie_app([ROOT], {ROOT: ["Dune Parte dos (2024).mkv", "Otra (2020).mkv"]})
    assert app._movie_present_on_ftp("Dune: Parte dos", "2024") is True


def test_movie_present_on_ftp_listado_sin_el_archivo_es_false():
    app = _movie_app([ROOT], {ROOT: ["Otra peli (2020).mkv"]})
    assert app._movie_present_on_ftp("Dune: Parte dos", "2024") is False


def test_movie_present_on_ftp_raiz_ilegible_es_none():
    # El FTP no pudo listar la carpeta (corte/timeout): no se afirma ausencia.
    app = _movie_app([ROOT], {ROOT: None})
    assert app._movie_present_on_ftp("Dune: Parte dos", "2024") is None


def test_movie_present_on_ftp_sin_conexion_es_none():
    app = _movie_app([ROOT], None)
    assert app._movie_present_on_ftp("Dune: Parte dos", "2024") is None


def test_movie_present_on_ftp_sin_raices_es_none():
    app = _movie_app([], {})
    assert app._movie_present_on_ftp("Dune: Parte dos", "2024") is None


def test_movie_present_on_ftp_busca_en_varias_raices():
    # En la primera no está; en la de pelis infantiles sí.
    peques = "/datos/pelispeques"
    app = _movie_app([ROOT, peques],
                     {ROOT: ["Otra (2020).mkv"],
                      peques: ["La Patrulla Canina La pelicula (2021).mkv"]})
    assert app._movie_present_on_ftp("La Patrulla Canina La pelicula", "2021") is True
