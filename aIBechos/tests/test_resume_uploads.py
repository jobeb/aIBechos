"""Reanudar solas, al arrancar, las subidas que quedaron a medias al cerrar.

_load_session apunta en _pending_resume_uploads las filas que estaban
subiéndose (con media_info y archivo local presente) y poco después de
arrancar _resume_interrupted_uploads las vuelve a encolar -- salvo que el
usuario lo haya apagado, que ya no estén, o que el archivo local no exista.
"""

from types import SimpleNamespace

from core.app_files_upload import FilesUploadMixin


class _Cfg(dict):
    def get(self, k, d=None):
        return super().get(k, d)


class _Host(FilesUploadMixin):
    def __init__(self, resume=True):
        self.config_data = _Cfg(resume_uploads_on_startup=resume)
        self.files = []
        self._pending_resume_uploads = []
        self._upload_running = False
        self.enqueued = None
        self.status_msgs = []

    def _enqueue_or_start(self, entries):
        self.enqueued = list(entries)

    def _set_status(self, msg, *a):
        self.status_msgs.append(msg)


def _entry(path, status="listo"):
    return SimpleNamespace(name=path.name, path=str(path),
                           status=status, media_info=object())


def test_reanuda_las_subidas_a_medias(tmp_path):
    f = tmp_path / "cap.mkv"
    f.write_bytes(b"x")
    e = _entry(f)
    h = _Host()
    h.files = [e]
    h._pending_resume_uploads = [e]

    h._resume_interrupted_uploads()

    assert h.enqueued == [e]
    # El apunte se consume: una segunda pasada no reencola nada.
    assert h._pending_resume_uploads == []
    h.enqueued = None
    h._resume_interrupted_uploads()
    assert h.enqueued is None


def test_apagado_no_reanuda(tmp_path):
    f = tmp_path / "cap.mkv"
    f.write_bytes(b"x")
    e = _entry(f)
    h = _Host(resume=False)
    h.files = [e]
    h._pending_resume_uploads = [e]

    h._resume_interrupted_uploads()

    assert h.enqueued is None


def test_archivo_local_desaparecido_no_reanuda(tmp_path):
    f = tmp_path / "ya_no_esta.mkv"   # nunca se crea
    e = _entry(f)
    h = _Host()
    h.files = [e]
    h._pending_resume_uploads = [e]

    h._resume_interrupted_uploads()

    assert h.enqueued is None


def test_entrada_ya_no_en_la_lista_no_reanuda(tmp_path):
    f = tmp_path / "cap.mkv"
    f.write_bytes(b"x")
    e = _entry(f)
    h = _Host()
    h.files = []              # se quitó entre _load_session y esta pasada
    h._pending_resume_uploads = [e]

    h._resume_interrupted_uploads()

    assert h.enqueued is None


def test_sin_nada_pendiente_no_hace_nada():
    h = _Host()
    h._resume_interrupted_uploads()
    assert h.enqueued is None
