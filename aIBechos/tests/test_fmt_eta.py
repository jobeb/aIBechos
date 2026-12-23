"""core/fmt.py::fmt_eta -- tiempo restante legible, compartido por la ETA de
la tanda de subida (Archivos) y la de cada descarga (Descargas)."""

from core.fmt import fmt_eta


def test_fmt_eta_segundos():
    assert fmt_eta(0) == "—"
    assert fmt_eta(-5) == "—"
    assert fmt_eta(45) == "45s"


def test_fmt_eta_minutos_con_segundos_a_dos_cifras():
    assert fmt_eta(600) == "10m 00s"
    assert fmt_eta(185) == "3m 05s"


def test_fmt_eta_horas():
    assert fmt_eta(3660) == "1h 01m"
    assert fmt_eta(7200) == "2h 00m"


def test_fmt_eta_no_revienta_con_basura():
    assert fmt_eta(None) == "—"
    assert fmt_eta("x") == "—"
