"""El hilo de la cola de subida nunca debe dejar _upload_running colgado.

Bug real: _queue_worker corría en un hilo SIN try/finally. Si algo lanzaba
una excepción (pool de conexión, prescan, red...), el hilo moría dejando
_upload_running=True, y a partir de ahí TODA subida manual salía en silencio
por "ya hay una subida en progreso" en _start_ftp_upload -- el botón "Subir
seleccionados" parecía roto para siempre hasta reiniciar la app.

_queue_worker_guarded envuelve al worker y garantiza recuperar el estado.
"""

import threading
from types import SimpleNamespace

from core.app_files_upload import FilesUploadMixin


class _Cfg(dict):
    def get(self, k, d=None):
        return super().get(k, d)


class _Host(FilesUploadMixin):
    def __init__(self):
        self.config_data = _Cfg(ftp_parallel=1, ftp_retries=0, ftp_host="h")
        self.files = []
        self._upload_queue = [SimpleNamespace(name="a", status="en_cola", media_info=object())]
        self._upload_running = True
        self._upload_cancel = threading.Event()
        self._upload_skip_of = {}
        self._upload_batch_size = 1
        self._upload_current_idx = 0
        self._upload_current_remote = "x"
        self.status_msgs = []
        self.restored = False
        self.released = None

    def after(self, _ms, fn):
        fn()

    def _set_status(self, msg, *a):
        self.status_msgs.append(msg)

    def _restore_ftp_row_buttons(self):
        self.restored = True

    def _release_manual_entries(self, entries):
        # Se guarda lo recibido para comprobar que llega la cola REAL, no [].
        self.released = list(entries)


def test_excepcion_en_el_worker_recupera_el_estado():
    h = _Host()
    pendiente = h._upload_queue[0]

    def boom():
        raise RuntimeError("pool explotó")
    h._queue_worker = boom

    h._queue_worker_guarded()

    assert h._upload_running is False, "la bandera debe quedar libre tras un fallo"
    assert h._upload_queue == []
    assert h._upload_batch_size == 0
    assert h._upload_skip_of == {}
    assert h.restored, "se restauran los botones de las filas"
    assert any("error" in m.lower() for m in h.status_msgs)
    # La reserva se suelta ANTES de vaciar la cola: debe recibir la entrada
    # pendiente, no una lista vacía (si no, quedaría vetada al automático).
    assert h.released == [pendiente]


def test_worker_que_termina_bien_no_dispara_recuperacion():
    h = _Host()

    def ok():
        # El worker real resetea esto en su epílogo; lo imitamos.
        h._upload_running = False
        h._upload_queue = []
        h._upload_batch_size = 0
    h._queue_worker = ok

    h._queue_worker_guarded()

    assert h._upload_running is False
    # No se añade el mensaje de recuperación por error ni se "re-restaura".
    assert not any("error -- vuelve" in m for m in h.status_msgs)
    assert h.restored is False
