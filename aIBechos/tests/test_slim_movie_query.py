"""Adelgazar una película busca solo por el título; el año va aparte
(expected_year) para puntuar. Con el año en la query Kad dejaba fuera las
versiones cuyo nombre no lo lleva."""

from types import SimpleNamespace

import pytest

from core.app_cleanup_core import CleanupCoreMixin


@pytest.mark.parametrize("name,year,want", [
    ("Noche en el museo 2 (2009)", "", ("Noche en el museo 2", 2009)),
    ("DC Liga de supermascotas (2022)", "2022", ("DC Liga de supermascotas", 2022)),
    ("Blade Runner 2049", "2017", ("Blade Runner 2049", 2017)),
    ("1917 (2019)", "", ("1917", 2019)),
    ("Amélie", "", ("Amélie", None)),
])
def test_query_pelicula_sin_ano(name, year, want):
    item = SimpleNamespace(media_type="movie", name=name, year=year)
    assert CleanupCoreMixin._slim_query_for(SimpleNamespace(), item, name + ".mkv") == want
