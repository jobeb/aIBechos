"""Prioridad de la búsqueda manual de aMule sobre las automáticas.

Bug real: las búsquedas automáticas (autocompletado, solicitudes...) lanzaban
su iter_search y BORRABAN en aMule los resultados de la búsqueda manual recién
hecha; al pulsar "Descargar", aMule ya no reconocía el resultado. Ahora las de
fondo (auto_download con priority=...) ceden el paso mientras la ventana manual
siga activa. Ver core/ec_priority.py.
"""

import threading
import time

import core.amule_download as ad
from core.ec_priority import ManualSearchPriority


def test_sin_actividad_no_hay_ventana():
    p = ManualSearchPriority()
    assert p.active() is False
    assert p.wait_until_clear() is True   # nada que esperar


def test_actividad_abre_ventana_y_expira():
    p = ManualSearchPriority()
    p.note_manual_activity(0.3)
    assert p.active() is True
    assert p.seconds_left() > 0
    time.sleep(0.4)
    assert p.active() is False


def test_clear_cierra_la_ventana():
    p = ManualSearchPriority()
    p.note_manual_activity(60)
    p.clear()
    assert p.active() is False


def test_wait_cede_al_cancelar():
    p = ManualSearchPriority()
    p.note_manual_activity(60)         # ventana larga
    cancel = threading.Event()
    cancel.set()
    t0 = time.monotonic()
    assert p.wait_until_clear(cancel=cancel) is False
    assert time.monotonic() - t0 < 1   # no se queda esperando


def test_wait_espera_a_que_termine_la_ventana():
    p = ManualSearchPriority()
    p.note_manual_activity(0.4)
    t0 = time.monotonic()
    assert p.wait_until_clear(poll=0.05) is True
    assert time.monotonic() - t0 >= 0.3   # esperó a que expirara


def test_wait_se_rinde_tras_el_tope():
    p = ManualSearchPriority()
    p.note_manual_activity(60)          # ventana que no expira en el test
    t0 = time.monotonic()
    assert p.wait_until_clear(max_wait=0.3, poll=0.05) is False
    assert time.monotonic() - t0 >= 0.3


# ── integración con auto_download ──

def test_background_active_cuenta_entradas_y_salidas():
    p = ManualSearchPriority()
    assert p.background_active() is False
    p.enter_background()
    assert p.background_active() is True
    p.enter_background()      # dos de fondo a la vez
    p.exit_background()
    assert p.background_active() is True
    p.exit_background()
    assert p.background_active() is False
    p.exit_background()       # de más no baja de cero
    assert p.background_active() is False


def test_auto_download_marca_background_mientras_busca(monkeypatch):
    """auto_download de fondo marca background_active mientras toca aMule y lo
    suelta al terminar -- lo que mira la pestaña Descargas para avisar."""
    monkeypatch.setattr(ad, "download_space_ok", lambda cfg: (True, 10 ** 12, 0))
    p = ManualSearchPriority()
    seen = {}

    class _FakeEc:
        def connect(self): pass
        def iter_search(self, *a, **k):
            seen["bg_durante"] = p.background_active()
            return iter([])
        def close(self): pass

    monkeypatch.setattr(ad, "ec_client_from_config", lambda cfg: _FakeEc())
    ad.auto_download({}, threading.Lock(), "algo", priority=p)
    assert seen["bg_durante"] is True        # marcado mientras buscaba
    assert p.background_active() is False     # liberado al terminar


def test_auto_download_de_fondo_cede_a_la_manual(monkeypatch):
    """Con una búsqueda manual activa y el worker cancelado, auto_download no
    abre conexión EC: devuelve 'cancelado' sin tocar aMule."""
    # Saltar el freno por espacio (si no, sondearía el FTP).
    monkeypatch.setattr(ad, "download_space_ok", lambda cfg: (True, 10 ** 12, 0))

    def _no_ec(cfg):
        raise AssertionError("no debería abrir conexión EC si cede a la manual")
    monkeypatch.setattr(ad, "ec_client_from_config", _no_ec)

    p = ManualSearchPriority()
    p.note_manual_activity(60)
    cancel = threading.Event()
    cancel.set()

    ok, why, h, name = ad.auto_download({}, threading.Lock(), "lo que sea",
                                        priority=p, cancel=cancel)
    assert ok is False and why == "cancelado"
