"""Un .xml de capítulos o un .nfo nunca es candidato a descargar. Real:
"Noche.en.el.museo.2...._chapters.xml" (1.1 KB) puntuó 92.5 al adelgazar
y gastó uno de los intentos del juez IA."""

from core.amule_client import AmuleSearchResult
from core.download_quality import best_result, eligible_results


def _r(i, name, size, sources=1):
    return AmuleSearchResult(i, name, size, sources)


def test_xml_y_nfo_fuera_de_los_elegibles():
    res = [_r(0, "Noche.en.el.museo.2.(2009).(Spanish.English.Subs).BDRip.1080p.x264-AC3"
                 ".by.mokesky.(hispashare.org)_chapters.xml", "1.1 KB"),
           _r(1, "Noche en el museo 2 2009.nfo", "13.5 KB"),
           _r(2, "Noche en el museo 2 (2009) BDRip 1080p Castellano.mkv", "2.10 GB", 4)]
    names = [r.name for r in eligible_results(res, True, 10_000_000_000)]
    assert names == [res[2].name]
    assert best_result(res, "Noche en el museo 2 2009", 2009, True).name == res[2].name
