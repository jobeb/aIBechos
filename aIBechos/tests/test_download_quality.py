import pytest

from core.download_quality import (score_download, best_result, is_adult_content,
                                   is_italian_only, is_vos_content, is_french_content,
                                   is_german_only, is_portuguese_only,
                                   eligible_results, set_only_complete,
                                   set_prefer_directplay,
                                   _typical_from_sizes)
from core.amule_client import AmuleSearchResult as R


def _r(number=1, name="Serie S01E01", size="500 MB", sources=5, complete=True):
    return R(number=number, name=name, size_human=size, sources=sources,
             complete=complete)


@pytest.fixture
def only_complete():
    """Activa "solo archivos completos" solo durante el test (el flag es
    estado de módulo: hay que devolverlo a False para no afectar al resto)."""
    set_only_complete(True)
    try:
        yield
    finally:
        set_only_complete(False)


def test_only_complete_excluye_parciales(only_complete):
    results = [_r(1, "Serie S01E01 1080p spa", sources=20, complete=False),
               _r(2, "Serie S01E01 720p spa", sources=4, complete=True)]
    # El parcial (mejor calidad y más fuentes) no se elige: gana el completo.
    assert best_result(results, "Serie S01E01").number == 2
    assert [r.number for r in eligible_results(results)] == [2]


def test_only_complete_sin_ningun_completo_no_elige_nada(only_complete):
    results = [_r(1, "Serie S01E01 1080p spa", sources=20, complete=False),
               _r(2, "Serie S01E01 720p spa", sources=8, complete=False)]
    assert best_result(results, "Serie S01E01") is None
    assert eligible_results(results) == []


def test_sin_flag_los_parciales_siguen_siendo_elegibles():
    # Por defecto (flag off) el comportamiento de siempre: un parcial vale.
    results = [_r(1, "Serie S01E01 1080p spa", sources=20, complete=False)]
    assert best_result(results, "Serie S01E01") is not None
    assert len(eligible_results(results)) == 1


@pytest.fixture
def prefer_directplay():
    """Activa "preferir formatos sin transcodificar" solo durante el test."""
    set_prefer_directplay(True)
    try:
        yield
    finally:
        set_prefer_directplay(False)


def test_directplay_premia_h264_aac_sobre_hevc(prefer_directplay):
    h264 = _r(1, "Serie S01E01 1080p spa x264 AAC")
    hevc = _r(2, "Serie S01E01 1080p spa x265 DTS")
    assert (score_download(h264, "Serie S01E01")
            > score_download(hevc, "Serie S01E01"))
    assert best_result([h264, hevc], "Serie S01E01").number == 1


def test_directplay_sin_flag_el_codec_no_cambia_la_nota():
    # Por defecto (flag off) H.264/AAC y HEVC/DTS puntúan igual: la
    # preferencia no está activa.
    h264 = _r(1, "Serie S01E01 1080p spa x264 AAC")
    hevc = _r(2, "Serie S01E01 1080p spa x265 DTS")
    assert score_download(h264, "Serie S01E01") == score_download(hevc, "Serie S01E01")


def test_directplay_neutro_si_el_nombre_no_declara_codec():
    plain = _r(1, "Serie S01E01 1080p spa")
    set_prefer_directplay(True)
    try:
        con = score_download(plain, "Serie S01E01")
    finally:
        set_prefer_directplay(False)
    sin = score_download(plain, "Serie S01E01")
    assert con == sin


def test_directplay_es_preferencia_no_filtro(prefer_directplay):
    # Aunque el único release sea HEVC/DTS, sigue siendo elegible y bajable.
    hevc = _r(1, "Serie S01E01 1080p spa x265 DTS", sources=10, complete=True)
    assert [r.number for r in eligible_results([hevc])] == [1]
    assert best_result([hevc], "Serie S01E01") is not None


def test_best_result_empty():
    assert best_result([]) is None


def test_best_result_movie_query_title_only_with_expected_year():
    """El botón ⬇ de la pestaña Películas busca SOLO por título (aMule
    rechaza consultas con paréntesis, visto de verdad con "Michael (2026)")
    y pasa el año aparte (expected_year) para que el mejor candidato declare
    ese año en su nombre."""
    results = [
        _r(1, "Dune.1984.720p.mkv", sources=2, complete=False),
        _r(2, "Dune (2021) [BluRay] [Spanish] 1080p.mkv", sources=12, complete=True),
        _r(3, "Dune Part Two.2024.1080p.mkv", sources=8, complete=True),
    ]
    best = best_result(results, "Dune", expected_year=2021)
    assert best is not None
    assert best.number == 2


def test_expected_year_premia_la_coincidencia():
    """Un release que declara el año pedido gana a uno que no lo declara
    (mismo título y calidad de imagen)."""
    con = score_download(_r(1, "Michael.2026.1080p.mkv"), expected_year=2026)
    sin = score_download(_r(1, "Michael.1080p.mkv"), expected_year=2026)
    assert con > sin


def test_expected_year_castiga_el_año_equivocado():
    """Un release de OTRO año (remake/relanzamiento) no debe ganar a la
    película pedida por tener mejor calidad."""
    bien = score_download(_r(1, "Michael.2026.720p.mkv"), expected_year=2026)
    mal  = score_download(_r(1, "Michael.2025.1080p.mkv"), expected_year=2026)
    assert bien > mal


def test_best_result_respeta_el_año_pedido():
    results = [
        _r(1, "Michael.2025.1080p.mkv", sources=12, complete=True),
        _r(2, "Michael.2026.720p.mkv", sources=5, complete=False),
    ]
    best = best_result(results, "Michael", expected_year=2026)
    assert best is not None
    assert best.number == 2


def test_sin_año_en_el_nombre_no_penaliza():
    """Si el nombre no declara ningún año no se puede comprobar: la
    puntuación no cambia (comportamiento previo)."""
    a = score_download(_r(1, "Michael.1080p.mkv"), expected_year=2026)
    b = score_download(_r(1, "Michael.1080p.mkv"))
    assert a == b


def test_movie_query_excluye_capitulos_de_serie():
    """Botón ⬇ de Películas (is_movie): la query va SOLO con el título, sin
    numeración. Un resultado con numeración de capítulo (SxxExx/NxNN) es de
    una serie y nunca debe elegirse como la película pedida, por muy bien
    que puntúe por idioma/calidad/fuentes. Real: el ⬇ de "Leo" bajó "Leo
    Talks 2x07", una serie que el usuario no tenía."""
    episodio = _r(1, "Leo Talks 2x07 1080p HDTV x264 Castellano.mkv",
                  sources=15, complete=True, size="1500 MB")
    pelicula = _r(2, "Leo.2023.1080p.WEB-DL.x264.Castellano.mkv",
                  sources=3, complete=False, size="2 GB")
    assert score_download(episodio, "Leo", expected_year=2023, is_movie=True) == 0.0
    assert score_download(episodio, "Leo", expected_year=2023, is_movie=False) > 0.0
    best = best_result([episodio, pelicula], "Leo", expected_year=2023, is_movie=True)
    assert best is not None
    assert best.number == 2


def test_movie_query_solo_capitulos_devuelve_none():
    """Si en una petición de película (is_movie) TODOS los resultados son
    capítulos de serie, no se destaca/descarga ninguno (best_result None),
    en vez de bajar el capítulo equivocado."""
    episodios = [
        _r(1, "Leo Talks 2x07 1080p HDTV x264 Castellano.mkv",
           sources=15, complete=True, size="1500 MB"),
        _r(2, "Leo Talks 2x08 1080p HDTV x264 Castellano.mkv",
           sources=12, complete=True, size="1500 MB"),
    ]
    assert best_result(episodios, "Leo", expected_year=2023, is_movie=True) is None


def test_movie_query_sin_año_tambien_excluye_capitulos():
    """El botón ⬇ de Películas pasa is_movie=True incluso cuando la película
    no tiene año (expected_year=None): los capítulos se siguen excluyendo."""
    episodio = _r(1, "Leo Talks 2x07 1080p HDTV x264 Castellano.mkv",
                  sources=15, complete=True, size="1500 MB")
    assert score_download(episodio, "Leo", is_movie=True) == 0.0


def test_best_result_none_below_minimum():
    """Si ningún resultado alcanza el umbral mínimo (nada que coincida de
    verdad con la búsqueda), no se destaca ninguno."""
    results = [
        _r(1, "archivo-aleatorio.bin", size="5 MB", sources=0, complete=False),
        _r(2, "xd", size="10 KB", sources=1, complete=False),
    ]
    assert best_result(results) is None


def test_best_result_picks_higher_quality_and_language():
    results = [
        _r(1, "Serie S01E01 720p", sources=3, complete=False),
        _r(2, "Serie S01E01 1080p spa HDTV x264", sources=7, complete=True),
        _r(3, "Serie S01E01 SD", sources=1, complete=False),
    ]
    assert best_result(results).number == 2


def test_best_result_returns_identity_of_element():
    results = [_r(1, "a 720p"), _r(2, "b 1080p")]
    assert best_result(results) is results[1]


def test_p2p_trusted_group_beats_generic():
    """Un release de un grupo español de P2P fiable (exploradoresp2p,
    grupots, hispashare, nocturniap2p) debe ganar a otro del mismo título
    sin esa señal, aunque el genérico tenga mejor resolución/fuentes."""
    generico = _r(1, "Leo Talks 2x07 1080p HDTV x264 Castellano.mkv",
                  sources=15, complete=True, size="1500 MB")
    fiable = _r(2, "Leo Talks 2x07 720p HDTV x264 Castellano-exploradoresp2p.mkv",
                sources=2, complete=False, size="900 MB")
    assert best_result([generico, fiable], "Leo Talks 2x07").number == 2


def test_p2p_trusted_group_variants():
    for name in ("[exploradoresp2p] Serie S01E01.mkv",
                 "Serie.S01E01.720p-Hispashare.org.mkv",
                 "Serie S01E01 nocturniap2p.mkv",
                 "Serie S01E01-grupots.mkv"):
        a = score_download(_r(1, name))
        b = score_download(_r(1, "Serie S01E01.mkv"))
        assert a > b, name


def test_p2p_trusted_group_not_in_regular_name():
    assert score_download(_r(1, "Serie S01E01 720p.mkv")) == \
        score_download(_r(1, "Serie S01E01 720p.mkv"))


def test_spanish_lang_gives_points():
    en = score_download(_r(1, "Serie S01E01 720p HDTV x264"))
    es = score_download(_r(1, "Serie S01E01 720p HDTV x264 Español"))
    assert es > en


def test_resolution_order():
    la = score_download(_r(1, "Serie 720p"))
    hd = score_download(_r(1, "Serie 1080p"))
    uhd = score_download(_r(1, "Serie 2160p 4K"))
    assert uhd > hd > la


def test_extension_preference():
    mkv = score_download(_r(1, "Serie S01E01.mkv"))
    avi = score_download(_r(1, "Serie S01E01.avi"))
    assert mkv > avi


def test_more_complete_sources_scores_higher():
    few = score_download(_r(1, "Serie S01E01 720p", sources=1, complete=False))
    many = score_download(_r(1, "Serie S01E01 720p", sources=12, complete=True))
    assert many > few


def test_size_wildly_wrong_penalized():
    tiny = score_download(_r(1, "Serie S01E01 1080p", size="5 KB"))
    sane = score_download(_r(1, "Serie S01E01 1080p", size="1200 MB"))
    assert sane > tiny


def test_size_heavy_loses_to_lighter_even_with_less_quality():
    """Caso real (botón ⬇ de "Scary Movie"): un archivo de 17 GB se elegía
    por delante de encodes ligeros porque el tamaño solo restaba -2. Ahora
    un release desproporcionadamente grande debe perder contra uno ligero
    del mismo título aunque tenga algo menos de calidad."""
    heavy = score_download(_r(1, "Scary.Movie.2000.1080p.BluRay.x264.Spanish.mkv",
                              size="17 GB", sources=10, complete=True))
    light = score_download(_r(2, "Scary.Movie.2000.720p.WEB-DL.x264.Spanish.mkv",
                              size="1.2 GB", sources=5, complete=False))
    assert light > heavy


def test_best_result_evita_el_release_gigante():
    """best_result elige el encode ligero (720p) por delante del remux de
    17 GB en 1080p -- el tamaño pesa más que unos pocos puntos de calidad."""
    results = [
        _r(1, "Scary.Movie.2000.1080p.BluRay.x264.Spanish.mkv", size="17 GB",
           sources=12, complete=True),
        _r(2, "Scary.Movie.2000.720p.WEB-DL.x264.Spanish.mkv", size="1.2 GB",
           sources=4, complete=False),
    ]
    best = best_result(results, "Scary Movie")
    assert best is not None
    assert best.number == 2


def test_calidad_sigue_importando_con_tamaños_razonables():
    """Con tamaños razonables el criterio de calidad no cambia: un 1080p de
    tamaño normal sigue ganando a un 720p ligero (el tamaño solo inclina la
    balanza cuando es desproporcionado)."""
    hd = score_download(_r(1, "Serie S01E01 1080p", size="1200 MB"))
    sd = score_download(_r(1, "Serie S01E01 720p", size="700 MB"))
    assert hd > sd


def test_episode_5gb_penalized_like_heavy_movie():
    """Caso real reportado: un CAPÍTULO de serie de 5 GB en 1080p se elegía
    porque el rango "razonable" de 1080p llegaba hasta 6 GB (caía dentro y
    sumaba +3). Ahora un episodio usa rangos más estrechos (1080p: 400 MB-2
    GB, 4K: 800 MB-4 GB): 5 GB queda desproporcionado y debe perder contra
    un encode normal del mismo capítulo, aunque tenga más fuentes."""
    heavy = score_download(_r(1, "Serie S01E01 1080p HDTV x264", size="5 GB",
                              sources=15, complete=True))
    normal = score_download(_r(2, "Serie S01E01 1080p WEB-DL x264", size="1.2 GB",
                                sources=3, complete=False))
    assert normal > heavy


def test_episode_4k_5gb_penalized():
    """En 4K el rango de episodio también se estrecha (hasta 4 GB): un
    capítulo de 5 GB en 2160p se penaliza igualmente."""
    heavy = score_download(_r(1, "Serie S01E01 2160p 4K HDR", size="5 GB",
                              sources=10, complete=True))
    normal = score_download(_r(2, "Serie S01E01 2160p 4K HDR", size="2.5 GB",
                                sources=4, complete=False))
    assert normal > heavy


def test_movie_5gb_not_penalized_as_episode():
    """Una PELÍCULA de 5 GB en 1080p es normal (rango de película: 500 MB-6
    GB): con is_movie=True no se aplican los límites estrechos de episodio.
    Ambas puntúan igual por tamaño (en rango, +3), sin la penalización por
    exceso que sufre el episodio del mismo tamaño."""
    peli = _r(1, "Mi.Pelicula.2020.1080p.BluRay.x264.mkv", size="5 GB",
              sources=8, complete=True)
    ligera = _r(1, "Mi.Pelicula.2020.1080p.BluRay.x264.mkv", size="1.2 GB",
                sources=8, complete=True)
    assert score_download(peli, "Mi Pelicula", expected_year=2020, is_movie=True) == \
        score_download(ligera, "Mi Pelicula", expected_year=2020, is_movie=True)


def test_best_result_prefers_matching_season_episode():
    """Buscando "2x04" NO debe elegirse un "22x04" de otra temporada solo por
    tener mejor calidad (real: el mejor candidato salía "Los Simpsons 22x04"
    en vez del 2x04 pedido)."""
    results = [
        _r(1, "Los Simpsons 2x04 Episode 720p", sources=3, complete=True),
        _r(2, "Los Simpsons 22x04 1080p spa HDTV x264", sources=9, complete=True),
    ]
    assert best_result(results, "Los Simpsons 2x04").number == 1


def test_season_episode_mismatch_outweighs_quality():
    """Con un capítulo de otra temporada que puntúa mucho mejor en calidad,
    la no-coincidencia de temporada/episodio debe mandar sobre la calidad."""
    wrong = score_download(_r(1, "Serie 22x04 2160p 4K spa x265 mkv", sources=12,
                              complete=True), "Serie 2x04")
    right = score_download(_r(2, "Serie 2x04 720p", sources=2, complete=False),
                           "Serie 2x04")
    assert right > wrong


def test_season_match_without_query_still_ranks_by_quality():
    """Sin consulta (query=""), la puntuación sigue siendo la clásica por
    calidad: todo el aparato de coincidencia de temporada queda inactivo."""
    low = score_download(_r(1, "Serie 720p"))
    high = score_download(_r(2, "Serie 1080p"))
    assert high > low


# ---- Porno / contenido adulto ----

def test_is_adult_content_detects_porn_markers():
    assert is_adult_content("Serie S01E01 XXX 1080p.mkv")
    assert is_adult_content("Serie S01E01 Porn 720p.avi")
    assert is_adult_content("Hentai Collection 4K.mkv")
    assert is_adult_content("Serie XXX Parody 1080p.mp4")
    assert not is_adult_content("Serie S01E01 1080p.mkv")
    assert not is_adult_content("Sex Education S01E01 1080p.mkv")  # título legítimo
    assert not is_adult_content("Adult Swim 2x04 720p.mkv")


def test_best_result_never_picks_porn_even_with_best_quality():
    """Un XXX 4K con muchas fuentes NO debe ganar jamás a un capítulo normal."""
    results = [
        _r(1, "Los Simpsons 2x04 XXX 2160p 4K spa", sources=50, complete=True),
        _r(2, "Los Simpsons 2x04 720p", sources=3, complete=False),
    ]
    best = best_result(results, "Los Simpsons 2x04")
    assert best is not None
    assert best.number == 2


def test_best_result_returns_none_when_only_porn():
    results = [
        _r(1, "XXX Porn 1080p.mkv", sources=99, complete=True),
        _r(2, "Hentai 4K.mkv", sources=10, complete=True),
    ]
    assert best_result(results, "Algo") is None


def test_porn_never_scores_above_threshold():
    assert score_download(_r(1, "XXX 4K 100 fuentes", sources=99, complete=True)) < 15.0
    assert score_download(_r(1, "Serie 720p", sources=3, complete=True)) >= 15.0


# ---- Precisión extra ----

def test_best_result_rejects_other_series_with_same_episode():
    """Buscando "Los Simpsons 2x04", un "Padre de Familia 2x04 1080p" (otra
    serie, misma numeración) NO debe ganar al capítulo de la serie pedida."""
    results = [
        _r(1, "Padre de Familia 2x04 1080p spa HDTV", sources=9, complete=True),
        _r(2, "Los Simpsons 2x04 720p", sources=3, complete=False),
    ]
    best = best_result(results, "Los Simpsons 2x04")
    assert best.number == 2


def test_best_result_prefers_real_episode_over_sample():
    """Un "sample" / "trailer" del capítulo NO debe ganar al capítulo entero."""
    results = [
        _r(1, "Serie S01E01 sample 1080p.mkv", sources=5, complete=True),
        _r(2, "Serie S01E01 720p.mkv", sources=3, complete=True),
    ]
    best = best_result(results, "Serie S01E01")
    assert best.number == 2


def test_non_video_extension_never_wins():
    """Un .emulecollection / .srt no es un capítulo descargable."""
    results = [
        _r(1, "Serie S01E01 1080p.emulecollection", sources=9, complete=True),
        _r(2, "Serie S01E01 720p.mkv", sources=3, complete=True),
    ]
    best = best_result(results, "Serie S01E01")
    assert best.number == 2


def test_cam_rip_penalized_over_web():
    """Una captura de cine (cam/screener) no debe ganar a una copia web."""
    low = score_download(_r(1, "Serie S01E01 CAM 1080p", sources=9, complete=True))
    good = score_download(_r(1, "Serie S01E01 WEB-DL 1080p", sources=3, complete=False))
    assert good > low


def test_latino_audio_counts_as_spanish():
    plain = score_download(_r(1, "Serie S01E01 1080p"))
    lat = score_download(_r(1, "Serie S01E01 1080p latino"))
    assert lat > plain


# ---- Catalán ----

def test_catalan_never_wins_over_spanish():
    """Un capítulo en catalán (aunque sea 1080p con muchas fuentes) no debe
    ganar a uno en español -- el usuario no quiere nada en catalán."""
    results = [
        _r(1, "Los Simpsons 2x04 català 1080p", sources=50, complete=True),
        _r(2, "Los Simpsons 2x04 castellano 720p", sources=3, complete=False),
    ]
    best = best_result(results, "Los Simpsons 2x04")
    assert best is not None
    assert best.number == 2


def test_catalan_detected_variants():
    for name in ("Serie S01E01 català.mkv",
                 "Serie S01E01 catalan 720p.mkv",
                 "Serie S01E01 Catalan 1080p.avi",
                 "Serie S01E01 VOSC.mkv",
                 "Serie S01E01 doblaje catalán.avi",
                 "Serie S01E01 Cat.Subs.x264.mkv",
                 "Serie S01E01 Catsubs 720p.mkv",
                 "Serie S01E01 Cat-Subs.x264.mkv",
                 "Serie S01E01 [Cat] 1080p.mkv",
                 "Serie S01E01 (CAT) 1080p.mkv"):
        cat = score_download(_r(1, name, sources=9, complete=True))
        es = score_download(_r(1, "Serie S01E01 castellano.mkv", sources=3,
                                complete=False))
        assert cat < es, f"catalán no penalizado: {name}"


def test_cat_token_alone_is_not_catalan():
    """"cat" suelto no delata catalán (puede ser categoría, cat-1, etc.); solo
    penalizan marcadores inequívocos (català/catalan/catala/vosc, Cat.Subs y
    el tag [Cat]/(CAT))."""
    assert score_download(_r(1, "Serie S01E01 cat 1080p.mkv")) >= 0
    assert score_download(_r(1, "Serie S01E01 categoria.mkv")) >= 0
    assert score_download(_r(1, "Serie S01E01 catwoman.mkv")) >= 0


def test_catalan_with_spanish_penalized_once():
    """Simplificación de Puntuación (peso único No español): catalán con
    español resta una sola vez (-60), igual que cualquier otro idioma con
    español. El catalán sin español sigue perdiendo contra el mismo
    release en español."""
    cat_dual = score_download(_r(1, "Serie 1x01 catalan castellano 1080p.mkv"), "Serie 1x01")
    es_only = score_download(_r(2, "Serie 1x01 castellano 1080p.mkv"), "Serie 1x01")
    assert es_only - cat_dual == 60.0
    cat_only = score_download(_r(1, "Serie 1x01 catalan 1080p.mkv"), "Serie 1x01")
    assert es_only > cat_only


def test_catalan_subtitle_release_never_wins_real_case():
    """Caso real reportado: "Crímenes - 1x11.Per.que.matem.720p.WEB-DL.AAC2.0.
    Cat.Subs.x264-Hera_72 (Crims).mkv" (en catalán) no debe ganar al release
    en español aunque tenga mejores fuentes."""
    cat = _r(1, "Crímenes - 1x11.Per.que.matem.720p.WEB-DL.AAC2.0.Cat.Subs.x264-Hera_72 (Crims).mkv",
             size="500 MB", sources=30, complete=True)
    es = _r(2, "Crímenes - 1x11.Capítulo once.castellano.720p.mkv",
            size="500 MB", sources=3, complete=False)
    assert best_result([cat, es], "Crímenes 1x11").number == 2


# ---- V.O.S. / Italiano (priorizar castellano) ----

def test_vos_never_wins_over_spanish_dub():
    """Un V.O.S. (audio original + subtítulos, sin doblaje) en 4K con muchas
    fuentes NO debe ganar a un capítulo doblado al castellano."""
    results = [
        _r(1, "Los Simpsons 2x04 2160p 4K VOSE", sources=50, complete=True),
        _r(2, "Los Simpsons 2x04 castellano 720p", sources=3, complete=False),
    ]
    best = best_result(results, "Los Simpsons 2x04")
    assert best is not None
    assert best.number == 2


def test_vos_detected_variants():
    for name in ("Serie S01E01 VOS.mkv",
                 "Serie S01E01 V.O.S. 1080p.mkv",
                 "Serie S01E01 VOSE.mkv",
                 "Serie S01E01 VOSE_ES 720p.mkv",
                 "Serie S01E01 VOSI.mkv",
                 "Serie S01E01 Versión original subtitulada.mkv",
                 "Serie S01E01 version original.mkv",
                 "Serie S01E01 V.O.S 1080p.mkv"):
        vos = score_download(_r(1, name, sources=9, complete=True))
        es = score_download(_r(1, "Serie S01E01 castellano.mkv", sources=3,
                                complete=False))
        assert vos < es, f"V.O.S. no penalizado: {name}"


def test_italian_never_wins_over_spanish():
    """Un release italiano (aunque sea 1080p con muchas fuentes) no debe ganar
    a uno en castellano."""
    results = [
        _r(1, "Los Simpsons 2x04 ITA 1080p", sources=50, complete=True),
        _r(2, "Los Simpsons 2x04 castellano 720p", sources=3, complete=False),
    ]
    best = best_result(results, "Los Simpsons 2x04")
    assert best is not None
    assert best.number == 2


def test_italian_detected_variants():
    for name in ("Serie S01E01 ITA.mkv",
                 "Serie S01E01 Italiano 720p.mkv",
                 "Serie S01E01 Italian 1080p.avi",
                 "Serie S01E01 Italiana 720p.mkv"):
        ita = score_download(_r(1, name, sources=9, complete=True))
        es = score_download(_r(1, "Serie S01E01 castellano.mkv", sources=3,
                                complete=False))
        assert ita < es, f"italiano no penalizado: {name}"


def test_vos_still_eligible_when_only_option():
    """V.O.S. se EXCLUYE del todo por petición del usuario (como el porno):
    aunque sea lo único disponible, no se elige (best_result None). Ver
    is_vos_content / is_french_content para VOSTFR."""
    results = [_r(1, "Serie 2x04 VOSE 1080p WEB-DL x264.mkv", sources=9, complete=True)]
    best = best_result(results, "Serie 2x04")
    assert best is None
    # Caso real VOSTFR también excluido
    r2 = _r(1, "Tensei Shitara Slime Datta Ken 4x10 VOSTFR Web (by OtakuNashi).ts", sources=9, complete=True)
    assert best_result([r2], "Tensei Shitara Slime Datta Ken 4x10") is None


def test_vos_and_ita_unrelated_words_not_penalized():
    """"vos"/"ita" no deben falsear coincidencias casuales (palabras normales
    del nombre no penalizadas)."""
    plain = score_download(_r(1, "Serie S01E01 720p castellano.mkv"))
    assert score_download(_r(1, "Serie S01E01 720p.mkv")) >= 0
    assert plain > score_download(_r(1, "Serie S01E01 720p.mkv"))


def test_resident_alien_real_case_es_with_ita_subs_loses_to_pure_english_spanish():
    """Caso real reportado por el usuario, contra datos reales de aMule:
    buscando "Resident Alien 4x04", el release [BRrip] con audio ENG-SPA pero
    SUBÍTULOS en italiano (ITA) no debe recomendarse por delante de la copia
    en inglés+castellano con subs. Ambos, en torno a 865 MB / 1080p."""
    ita_subs = _r(1, "[BRrip] Resident Alien 4x04 - Truth Hurts (USA-2025) "
                     "[1080P-H264-AC3 ENG-SPA] [ITA subbed MiMMo - ottimo] [HDitaly].mkv",
                  size="865 MB", sources=1, complete=False)
    es = _r(2, "Resident.Alien.4x04.La.verdad.duele.(Spanish.English.Subs)."
               "WEBRip.1080p.x264-AC3.mkv",
            size="865 MB", sources=1, complete=False)
    assert best_result([ita_subs, es], "Resident Alien 4x04").number == 2


def test_italian_only_never_downloaded_even_when_only_option():
    """Caso real: buscando "Star Trek Strange New Worlds 4x04" solo aparece un
    release italiano (sin ningún español). No debe descargarse nada (best_result
    devuelve None), en vez de bajar el italiano porque "pasa el umbral"."""
    ita = _r(1, "Star.Trek.Strange.New.Worlds.4x04.Un.Caso.Di.Chiaroscuro."
                "ITA.AMZN.WEB-DLRip.x264-UBi.mkv",
             size="536 MB", sources=1, complete=False)
    assert is_italian_only(ita.name)
    assert score_download(ita, "Star Trek Strange New Worlds 4x04") < 15.0
    assert best_result([ita], "Star Trek Strange New Worlds 4x04") is None


def test_italian_detected_from_title_without_ita_token():
    """Un nombre sin token ITA pero con título traducido al italiano (>=2
    palabras-función inequívocas) también se considera solo-italiano."""
    name = "Star.Trek.Strange.New.Worlds.4x04.Una.Storia.Di.Guerra.mkv"
    assert is_italian_only(name)
    assert best_result([_r(1, name)], "Star Trek Strange New Worlds 4x04") is None


def test_italian_with_spanish_audio_stays_eligible():
    """Un release con audio español + subs en italiano (ENG-SPA + ITA subbed)
    NO es "solo italiano": se mantiene como candidato de emergencia (penalizado,
    pero elegible si no hay otra cosa en español)."""
    name = "[BRrip] Resident Alien 4x04 - Truth Hurts (USA-2025) " \
           "[1080P-H264-AC3 ENG-SPA] [ITA subbed MiMMo - ottimo] [HDitaly].mkv"
    assert not is_italian_only(name)
    r = _r(1, name, size="865 MB", sources=1, complete=False)
    assert best_result([r], "Resident Alien 4x04") is not None


def test_spanish_title_words_not_flagged_as_italian():
    """El castellano no debe caer en los marcadores de título italiano
    (palabras sueltas como "la"/"un"/"de" compartidas no bastan: se exigen >=2
    marcadores inequívocos y ausencia de rastro de español)."""
    assert not is_italian_only("Serie 4x04 La verdad duele 720p castellano.mkv")
    assert not is_italian_only("Serie 4x04 Un nuevo comienzo español.mkv")
    assert not is_italian_only("Serie 4x04 El día de la bestia español.mkv")


def test_french_bare_fr_tag_excluded_doctor_who():
    """Caso real: Doctor Who 3x12 con tag FR suelto se elegía porque
    _FRA_RE no cubría el FR sin más (solo VOSTFR/VF/FRENCH)."""
    name = "Doctor.Who.2005.3x12.FR.720p.HDTV.x264.mkv"
    assert is_french_content(name)
    assert score_download(_r(1, name, size="800 MB", sources=50, complete=True),
                          "Doctor Who 2005 3x12") == 0.0
    assert best_result([_r(1, name, size="800 MB", sources=50, complete=True)],
                       "Doctor Who 2005 3x12") is None


def test_french_tag_variants_excluded():
    for tag in ("TRUEFRENCH", "VFF", "VQ", "F.R.", "[FR]", "VOSTFR"):
        name = f"Serie 1x02 {tag} 720p.mkv"
        assert is_french_content(name), tag
        assert best_result([_r(1, name)], "Serie 1x02") is None, tag


def test_fr_inside_normal_words_not_flagged():
    """"fr" dentro de palabras normales no marca francés."""
    assert not is_french_content("Franklin 1x01 La verdad 720p.mkv")
    assert not is_french_content("Alfred.Hitchcock.2x03.720p.mkv")
    assert not is_french_content("Serie 1x01 720p castellano.mkv")


def test_french_with_spanish_stays_eligible():
    """Francés + castellano (dual/subs): no se excluye, como el italiano
    dual — el español manda."""
    name = "Serie 3x12 FRENCH Spanish subs 720p.mkv"
    assert not is_french_content(name)
    assert best_result([_r(1, name)], "Serie 3x12") is not None


def test_french_never_beats_spanish():
    """Aunque el FR tenga más fuentes y resolución, el español gana."""
    fr = _r(1, "Doctor.Who.2005.3x12.FR.1080p.HDTV.x264.mkv",
            size="1500 MB", sources=100, complete=True)
    es = _r(2, "Doctor.Who.2005.3x12.720p.HDTV.x264-GrupoTS.mkv",
            size="800 MB", sources=5, complete=True)
    assert best_result([fr, es], "Doctor Who 2005 3x12").number == 2


def test_german_only_excluded_dual_penalized():
    assert is_german_only("Serie 4x04 GERMAN 1080p.mkv")
    assert is_german_only("Serie 4x04 -GER- 720p.mkv")
    assert best_result([_r(1, "Serie 4x04 GERMAN 1080p.mkv")], "Serie 4x04") is None
    # Con castellano sigue elegible pero no gana al español puro.
    dual = _r(1, "Serie 4x04 GERMAN castellano 1080p.mkv", size="1 GB", sources=50, complete=True)
    assert not is_german_only(dual.name)
    es = _r(2, "Serie 4x04 castellano 720p.mkv", size="500 MB", sources=5, complete=True)
    assert best_result([dual, es], "Serie 4x04").number == 2


def test_portuguese_only_excluded_dual_stays_eligible():
    assert is_portuguese_only("Serie 5x01 DUBLADO 720p.mkv")
    assert is_portuguese_only("Serie 5x01 PORTUGUESE 720p.mkv")
    assert best_result([_r(1, "Serie 5x01 DUBLADO 720p.mkv")], "Serie 5x01") is None
    dual = "Serie 5x01 DUBLADO castellano 720p.mkv"
    assert not is_portuguese_only(dual)
    assert best_result([_r(1, dual)], "Serie 5x01") is not None


def test_ger_por_inside_normal_words_not_flagged():
    assert not is_german_only("Serie 1x01 El gerente 720p.mkv")
    assert not is_portuguese_only("Serie 1x01 El puerto 720p.mkv")


def test_user_trusted_group_bonus():
    """Un grupo extra de confianza (Ajustes → Servidor → Proveedores)
    puntúa como los built-in."""
    from core.download_quality import (
        set_provider_lists, is_trusted_provider, _BUILTIN_TRUSTED)
    set_provider_lists(trusted=[*_BUILTIN_TRUSTED, "migrupo"], blocked=[])
    try:
        assert is_trusted_provider("Serie 1x01 MiGrupo 720p.mkv")
        a = _r(1, "Serie 1x01 migrupo 720p.mkv", size="500 MB", sources=5, complete=True)
        b = _r(2, "Serie 1x01 otrogrupo 720p.mkv", size="500 MB", sources=5, complete=True)
        assert score_download(a, "Serie 1x01") > score_download(b, "Serie 1x01")
        assert best_result([b, a], "Serie 1x01").number == 1
    finally:
        set_provider_lists(trusted=list(_BUILTIN_TRUSTED), blocked=[])


def test_trusted_list_is_authoritative():
    """La lista del box MANDA: quitar 'grupots' le quita el bonus (no hay
    bonus escondido), y el match lleva guardas ('xgrupots' no vale)."""
    from core.download_quality import (
        set_provider_lists, is_trusted_provider, _BUILTIN_TRUSTED)
    set_provider_lists(trusted=["migrupo"], blocked=[])
    try:
        assert not is_trusted_provider("Serie 1x01 grupots 720p.mkv")
        assert not is_trusted_provider("Serie 1x01 xgrupots 720p.mkv")
        assert not is_trusted_provider("Serie 1x01 grupots2 720p.mkv")
        assert is_trusted_provider("Serie 1x01 [MiGrupo] 720p.mkv")
    finally:
        set_provider_lists(trusted=list(_BUILTIN_TRUSTED), blocked=[])
    assert is_trusted_provider("Serie 1x01 grupots 720p.mkv")
    assert is_trusted_provider("Serie 1x01 Hispashare.org 720p.mkv")


def test_user_blocked_group_excluded_even_with_spanish():
    """Una marca extra bloqueada (Ajustes → Servidor → Proveedores)
    excluye SIEMPRE, también con español además: la marca dice quién
    lo hizo, no en qué idioma está (y el "español" a veces son solo
    subtítulos). Real: "Dragon.Ball.Daima.1x05.Jap.SUB.Esp-Spa...
    by.Skuallo" se descargaba con skuallo bloqueado porque el "Spa"
    de subtítulos contaba como español y cancelaba el veto."""
    from core.download_quality import set_provider_lists, is_user_blocked
    set_provider_lists(trusted=None, blocked=["mallocgroup", "skuallo"])
    try:
        name = "Serie 1x01 mallocgroup 720p.mkv"
        assert is_user_blocked(name)
        assert score_download(_r(1, name), "Serie 1x01") == 0.0
        assert best_result([_r(1, name)], "Serie 1x01") is None
        dual = "Serie 1x01 mallocgroup castellano 720p.mkv"
        assert is_user_blocked(dual)
        assert score_download(_r(1, dual), "Serie 1x01") == 0.0
        assert best_result([_r(1, dual)], "Serie 1x01") is None
        subs = ("Dragon.Ball.Daima.1x05.Jap.SUB.Esp-Spa.1080p.AAC.20."
                "H265.by.Skuallo.mkv")
        assert is_user_blocked(subs)
        assert best_result(
            [_r(1, subs, size="800 MB", sources=10, complete=True)],
            "Dragon Ball Daima 1x05") is None
        from core.download_quality import explain_score, user_blocked_match
        assert user_blocked_match(subs) == "Skuallo"
        assert "Skuallo" in explain_score(
            _r(1, subs, size="800 MB", sources=10, complete=True),
            "Dragon Ball Daima 1x05")
    finally:
        set_provider_lists(trusted=None, blocked=[])


def test_user_lists_invalid_entries_ignored():
    """Vacíos/duplicados/comentarios se limpian; un string suelto vale
    como un grupo; tras resetear, todo vuelve a la base."""
    from core.download_quality import (
        set_provider_lists, is_trusted_provider, is_user_blocked,
        parse_provider_lines, _BUILTIN_TRUSTED)
    assert parse_provider_lines(
        "# Fijos del sistema:\n# FR, ITA\n\nmigrupo\nMiGrupo\n  \n") == ["migrupo"]
    set_provider_lists(trusted=["", "  ", None, "Ok", "ok"], blocked="soloeste")
    try:
        assert is_trusted_provider("x OK y")
        assert is_user_blocked("x SoloEste y")
        assert not is_trusted_provider("x otra cosa y")
    finally:
        set_provider_lists(trusted=list(_BUILTIN_TRUSTED), blocked=[])
    assert is_trusted_provider("x grupots y")
    assert not is_user_blocked("x SoloEste y")


# ---- Misma serie, no solo misma numeración (real: "Lucky" eligió "Lucky Luke") ----

def test_un_nombre_contenido_en_otro_no_es_la_misma_serie():
    """Estar contenido no basta: "Lucky" no es "Lucky Luke" y "Girls" no es
    "Good Girls Revolt", "Such Brave Girls" ni "Las chicas Gilmore
    (Gilmore Girls)" (real: una solicitud de Girls bajó las tres). Un
    nombre corto se pone con el template de aMule de la serie."""
    luke = _r(1, "Lucky Luke 1x01 El solitario (Spanish French Subs) WEB-DL 1080p x264-EAC3.mkv",
              size="1200 MB", sources=15, complete=True)
    assert score_download(luke, "Lucky 1x01") == 0.0
    for name in ("Good girls revolt 1x10 El periodista [HDit][Spanish-English][grupots].avi",
                 "Such.Brave.Girls.1x10.(Spanish.Subs).WEB-DL.1080p.x264-AAC.mkv",
                 "Las.Chicas.Gilmore.(Gilmore.Girls).-.1x10.-.Lorelai.(Spa-Eng).HD.1080p.mkv"):
        assert score_download(_r(1, name, size="800 MB", sources=10, complete=True),
                              "Girls 1x10") == 0.0, name
    ok = _r(2, "Girls.1x10.Lo.que.sea.(Spanish.English.Subs).WEB-DL.1080p.x264-EAC3.mkv",
            size="800 MB", sources=10, complete=True)
    assert score_download(ok, "Girls 1x10") > 0.0


def test_template_corto_exige_coincidir_con_el_template():
    """Con template "Slime {temporada}x{episodio}" la consulta es "Slime
    4x10": vale el archivo que se llama así, no el título largo que lo
    contiene."""
    largo = _r(1, "Tensei Shitara Slime Datta Ken 4x10 Castellano 1080p.mkv",
               size="500 MB", sources=10, complete=True)
    corto = _r(2, "Slime 4x10 Castellano 1080p.mkv", size="500 MB", sources=10, complete=True)
    assert score_download(largo, "Slime 4x10") == 0.0
    assert score_download(corto, "Slime 4x10") > 0.0


def test_same_series_with_annotation_still_matches():
    """El modo estricto no rompe las anotaciones legítimas: "Desencanto
    (Disenchantment)" sigue siendo "Desencanto", y "Ranma ½" es "Ranma
    (1989)" -- se conserva la reutilización de nombres cortos/largos."""
    r1 = _r(1, "Desencanto (Disenchantment) 1x01 720p.mkv", size="500 MB")
    r2 = _r(2, "Ranma (1989) 1x01 720p.mkv", size="500 MB")
    assert score_download(r1, "Desencanto 1x01") > 0.0
    assert score_download(r2, "Ranma 1x01") > 0.0


def test_bracket_group_prefix_does_not_break_series_match():
    """Los releases reales anteponen el tag de grupo al título ("[BRrip]
    Resident Alien"); el tag no debe hacer que falle la coincidencia de
    serie."""
    r = _r(1, "[BRrip] Resident Alien 4x04 - Truth Hurts 720p.mkv", size="500 MB")
    assert score_download(r, "Resident Alien 4x04") > 0.0


def test_entre_dos_candidatos_gana_la_serie_pedida():
    """Aunque "Lucky Luke 1x01" tenga mejor calidad y más fuentes, se pidió
    "Lucky 1x01": gana el de la serie pedida."""
    luke = _r(1, "Lucky Luke 1x01 El solitario (Spanish French Subs) WEB-DL 1080p x264-EAC3.mkv",
              size="1200 MB", sources=15, complete=True)
    real = _r(2, "Lucky 1x01 720p WEB-DL x264 Castellano.mkv",
              size="600 MB", sources=3, complete=False)
    best = best_result([luke, real], "Lucky 1x01")
    assert best is not None
    assert best.number == 2


def test_titulo_corto_generico_no_acepta_substring():
    """Real: buscando "From 2x02" se descargó "Mike Judge Presents Tales From
    the Tour Bus 2x02..." porque "from" está contenido en el título largo.
    Ningún título se acepta por estar contenido en otro (ver
    test_un_nombre_contenido_en_otro_no_es_la_misma_serie)."""
    tour = _r(1, "Mike Judge Presents Tales From the Tour Bus 2x02 Rick James (Parte uno) [HDiT 720p h264 AC3 5.1 subs][spanish-english][grupots].mkv",
              size="800 MB", sources=20, complete=True)
    assert score_download(tour, "From 2x02") == 0.0
    assert best_result([tour], "From 2x02") is None
    # El exacto sí pasa
    real = _r(2, "From 2x02 720p WEB-DL Castellano.mkv",
              size="600 MB", sources=5, complete=True)
    assert best_result([tour, real], "From 2x02") is not None
    assert best_result([tour, real], "From 2x02").number == 2


MB = 1024 * 1024


def test_typical_sin_mayoria_usa_mediana_global():
    """Stuart T01 real: reparto disperso {2:2, 3:1, 5:2, 6:1, 9:1} sin ningún
    bucket con mayoría. La mediana global (~1042MB) es más fiel que el bucket
    más pequeño (que daba 470MB con solo 2 ficheros de 7)."""
    sizes = [int(x * MB) for x in (452, 531, 781, 1042, 1081, 1222, 1941)]
    assert _typical_from_sizes(sizes) == int(1042 * MB)


def test_typical_con_mayoria_usa_ese_bucket():
    """Los Simpson T03: todo en el bucket 2 → mediana del bucket."""
    sizes = [int(x * MB) for x in (422, 469, 475, 484, 492, 584)]
    assert _typical_from_sizes(sizes) == (int(475 * MB) + int(484 * MB)) // 2


def test_typical_vacio_es_none():
    assert _typical_from_sizes([]) is None


def test_stuart_desproporcionado_pierde_aun_con_grupots():
    """Con típico ~1042MB, un release de 2,5GB (ratio 2,4) pierde contra uno
    de tamaño coherente aunque lleve GrupoTS."""
    big = _r(1, "Stuart 1x01 [WebDL 1080p Dual][GrupoTS].mkv",
             size="2.5 GB", sources=4, complete=True)
    ok = _r(2, "Stuart 1x01 castellano 1080p x264.mkv",
            size="1.0 GB", sources=3, complete=True)
    assert score_download(big, "Stuart 1x01", typical_size=int(1042 * MB)) < \
        score_download(ok, "Stuart 1x01", typical_size=int(1042 * MB))


# ---- V.O.S. con letras separadas (real: "El Arca" 3x01 con "V O S") ----

def test_vos_con_espacios_se_excluye():
    """Caso real: El Arca 3x01 traía "V O S" con espacios y se coló porque
    _VOS_RE solo admitía puntos entre letras. Todas las variantes con
    espacios/puntos se excluyen igual que VOS."""
    for name in ("El Arca 3x01 V O S 720p x264.mkv",
                 "El Arca 3x01 V. O. S. 720p x264.mkv",
                 "El Arca 3x01 V.O.S.E. 720p x264.mkv",
                 "El Arca 3x01 VOSE 720p x264.mkv"):
        assert is_vos_content(name), name
        assert best_result([_r(1, name)], "El Arca 3x01") is None, name


def test_vos_no_falsea_palabras_normales():
    """La guarda inicial evita que títulos con "vos" dentro ("objetivos",
    "nuevos", "vivos") se marquen como V.O.S. y queden excluidos con 0.0."""
    for name in ("Serie 1x01 Los objetivos 720p.mkv",
                 "Serie 1x01 Nuevos comienzos 720p.mkv",
                 "Serie 1x01 Vivos por los pelos 720p.mkv",
                 "Serie 1x01 Conversión original 720p.mkv"):
        assert not is_vos_content(name), name
        assert score_download(_r(1, name), "Serie 1x01") > 0.0, name


def test_vos_tras_guion_bajo_sigue_cazando():
    """SUB_VOS y VOS_x264 son etiquetas de verdad: el "_" no protege."""
    assert is_vos_content("Serie 1x01 SUB_VOS x264.mkv")
    assert is_vos_content("Serie 1x01 VOS_x264.mkv")


def test_vos_explicito_con_spanish_subs_se_excluye():
    """Caso real 2026-09-18: el autocompletado descargó 'Star Trek Strange
    New Worlds 4x09 ... (V.O.S. Spa-Eng) - Spanish subs integrados by
    JuAnItO' como si fuera castellano. 'Spanish/subs' describe muchas
    veces solo los subtítulos, así que la etiqueta VOS explícita manda."""
    name = ("Star Trek Strange New Worlds (2022) 4x09 1080p - Once La'An a "
            "Time (V.O.S. Spa-Eng) - Spanish subs integrados by JuAnItO.mkv")
    assert is_vos_content(name)
    assert best_result([_r(1, name)], "Star Trek Strange New Worlds 4x09") is None
    for variant in ("Serie 1x01 VOS Spanish subs 720p.mkv",
                    "Serie 1x01 (V.O.S.) [Spanish] 720p.mkv",
                    "Serie 1x01 VOSE subtitulada castellano.mkv",
                    "Serie 1x01 version original subtitulada spanish subs.mkv"):
        assert is_vos_content(variant), variant
        assert best_result([_r(1, variant)], "Serie 1x01") is None, variant


def test_vos_explicito_con_dual_sigue_elegible():
    """Dual = doble audio real: aunque el nombre traiga etiqueta VOS, se
    mantiene como candidato de emergencia (igual que is_italian_only con
    dual ENG-SPA)."""
    name = "Serie 1x01 VOSE Dual Spa-Eng 720p.mkv"
    assert not is_vos_content(name)
    assert best_result([_r(1, name)], "Serie 1x01") is not None


# ---- Listas editables de idioma y otros filtros (híbrido motor+listas) ----

def _default_langs():
    """Listas de idioma "de fábrica" para restaurar entre tests: sin
    extras en los idiomas extranjeros y la lista inicial del español (que
    ya no tiene motor fijo detrás: vaciarla es no reconocer el castellano)."""
    from core.download_quality import LANG_KINDS, BUILTIN_LANG_MARKERS
    return {k: (list(BUILTIN_LANG_MARKERS["es"]) if k == "es" else []) for k in LANG_KINDS}


def _reset_download_filters():
    from core.download_quality import (
        set_filter_lists, set_score_weights, set_provider_lists,
        LANG_KINDS, _BUILTIN_TRUSTED)
    set_filter_lists(langs=_default_langs(),
                     adult=[], sample=[], scr=[], exts=[])
    set_score_weights(None)
    set_provider_lists(trusted=list(_BUILTIN_TRUSTED), blocked=[])


def test_user_lang_marker_excludes_like_builtin():
    """Un marcador de la lista editable de idioma excluye como el motor,
    salvo con español además (misma regla)."""
    from core.download_quality import set_filter_lists, is_french_content
    set_filter_lists(langs={"fr": ["chti"]}, adult=None, sample=None,
                     scr=None, exts=None)
    try:
        name = "Serie 1x01 chti 720p.mkv"
        assert is_french_content(name)
        assert score_download(_r(1, name), "Serie 1x01") == 0.0
        assert best_result([_r(1, name)], "Serie 1x01") is None
        dual = "Serie 1x01 chti castellano 720p.mkv"
        assert not is_french_content(dual)
        assert best_result([_r(1, dual)], "Serie 1x01") is not None
    finally:
        _reset_download_filters()
    assert not is_french_content("Serie 1x01 chti 720p.mkv")


def test_user_vos_marker_needs_no_dual():
    """Un marcador VOS de la lista editable excluye; con dual se permite."""
    from core.download_quality import set_filter_lists, is_vos_content
    set_filter_lists(langs={"vos": ["ovni-subs"]}, adult=None, sample=None,
                     scr=None, exts=None)
    try:
        assert is_vos_content("Serie 1x01 OVNI-SUBS 720p.mkv")
        assert not is_vos_content("Serie 1x01 OVNI-SUBS Dual 720p.mkv")
    finally:
        _reset_download_filters()


def test_user_catalan_marker_penalizes_once():
    """Un marcador catalán de la lista editable resta una sola vez (-60,
    peso No español), con o sin español además."""
    from core.download_quality import set_filter_lists
    set_filter_lists(langs={"ca": ["barretina"]}, adult=None, sample=None,
                     scr=None, exts=None)
    try:
        solo = score_download(_r(1, "Serie 1x01 barretina 720p.mkv"), "Serie 1x01")
        limpio = score_download(_r(1, "Serie 1x01 720p.mkv"), "Serie 1x01")
        assert solo < limpio
        dual = score_download(_r(1, "Serie 1x01 barretina castellano 720p.mkv"), "Serie 1x01")
        solo_es = score_download(_r(1, "Serie 1x01 castellano 720p.mkv"), "Serie 1x01")
        assert solo_es - dual == 60.0
    finally:
        _reset_download_filters()


def test_user_adult_marker_excludes():
    """Un marcador adulto de la lista editable excluye como el motor."""
    from core.download_quality import set_filter_lists, is_adult_content
    set_filter_lists(langs=None, adult=["miadulto"], sample=None, scr=None,
                     exts=None)
    try:
        name = "Serie 1x01 MiAdulto 1080p.mkv"
        assert is_adult_content(name)
        assert score_download(_r(1, name), "Serie 1x01") == 0.0
        assert best_result([_r(1, name)], "Serie 1x01") is None
    finally:
        _reset_download_filters()
    assert not is_adult_content("Serie 1x01 MiAdulto 1080p.mkv")


def test_user_sample_scr_markers_penalize():
    """Muestras y cams de las listas editables restan como el motor."""
    from core.download_quality import set_filter_lists
    base = score_download(_r(1, "Serie 1x01 720p.mkv"), "Serie 1x01")
    set_filter_lists(langs=None, adult=None, sample=["avance"],
                     scr=["cinecutre"], exts=None)
    try:
        assert score_download(_r(1, "Serie 1x01 avance 720p.mkv"), "Serie 1x01") < base
        assert score_download(_r(1, "Serie 1x01 cinecutre 720p.mkv"), "Serie 1x01") < base
    finally:
        _reset_download_filters()


def test_user_ext_marker_penalizes():
    """Una extensión de la lista editable penaliza como las del motor."""
    from core.download_quality import set_filter_lists
    set_filter_lists(langs=None, adult=None, sample=None, scr=None,
                     exts=["wmv"])
    try:
        wmv = score_download(_r(1, "Serie 1x01.wmv"), "Serie 1x01")
        mkv = score_download(_r(1, "Serie 1x01.mkv"), "Serie 1x01")
        assert wmv < mkv
    finally:
        _reset_download_filters()


def test_kagome_is_plain_blocked_not_italian():
    """Kagome ya no es italiano fijo del motor: sin ITA ni título en
    italiano no excluye por idioma; excluye por la lista de bloqueados."""
    from core.download_quality import (
        set_provider_lists, is_italian_only, is_user_blocked,
        _BUILTIN_TRUSTED)
    assert not is_italian_only("Serie 1x01 720p Kagome.mkv")
    set_provider_lists(trusted=None, blocked=["kagome"])
    try:
        assert is_user_blocked("Serie 1x01 720p Kagome.mkv")
        assert score_download(_r(1, "Serie 1x01 720p Kagome.mkv"), "Serie 1x01") == 0.0
    finally:
        set_provider_lists(trusted=list(_BUILTIN_TRUSTED), blocked=[])


def test_weights_override_flips_ranking():
    """Cambiar un peso invierte el ranking (español manda por defecto;
    restándole, gana la resolución)."""
    from core.download_quality import set_score_weights
    a = _r(1, "Serie 1x01 720p castellano.mkv", sources=5, complete=True)
    b = _r(2, "Serie 1x01 1080p.mkv", sources=5, complete=True)
    assert best_result([a, b], "Serie 1x01").number == 1
    set_score_weights({"spanish": -50.0})
    try:
        assert best_result([a, b], "Serie 1x01").number == 2
    finally:
        set_score_weights(None)
    assert best_result([a, b], "Serie 1x01").number == 1


def test_weights_garbage_ignored():
    """Claves desconocidas y valores no numéricos no rompen ni cambian nada."""
    from core.download_quality import set_score_weights
    before = score_download(_r(1, "Serie 1x01 720p castellano.mkv"), "Serie 1x01")
    set_score_weights({"spanish": "mucho", "noexiste": 5, "res_1080": float("nan"),
                       "trusted": True, "non_spanish": float("inf")})
    try:
        after = score_download(_r(1, "Serie 1x01 720p castellano.mkv"), "Serie 1x01")
        assert after == before
    finally:
        set_score_weights(None)


def test_min_best_score_threshold_is_configurable():
    """Con el umbral por las nubes nada se destaca; al restaurarlo, sí."""
    from core.download_quality import set_score_weights
    bueno = _r(1, "Serie 1x01 1080p castellano.mkv", sources=10, complete=True)
    assert best_result([bueno], "Serie 1x01") is not None
    set_score_weights({"min_best_score": 10000.0})
    try:
        assert best_result([bueno], "Serie 1x01") is None
    finally:
        set_score_weights(None)
    assert best_result([bueno], "Serie 1x01") is not None


# ---- Puntuación simplificada (pesos únicos) ----

def test_non_spanish_penalizes_only_once():
    """Varios idiomas con español restan una sola vez (-60), no una por
    idioma: el peso No español es único."""
    dual = score_download(_r(1, "Serie 1x01 ITA GER castellano 1080p.mkv"), "Serie 1x01")
    solo_es = score_download(_r(2, "Serie 1x01 castellano 1080p.mkv"), "Serie 1x01")
    assert solo_es - dual == 60.0


def test_trusted_provider_always_full_bonus():
    """Sin bonus reducido por tamaño atípico: la confianza siempre da +25
    (el tamaño ya penaliza por su cuenta)."""
    a = _r(1, "Serie 1x01 grupots 720p.mkv", size="500 MB", sources=5, complete=True)
    b = _r(2, "Serie 1x01 otrogrupo 720p.mkv", size="500 MB", sources=5, complete=True)
    tiny = 100 * 1024 * 1024
    sa = score_download(a, "Serie 1x01", typical_size=tiny)
    sb = score_download(b, "Serie 1x01", typical_size=tiny)
    assert sa - sb == 25.0


def test_size_has_single_bad_band():
    """Tamaño simplificado: proporcionado suma, desviado resta EN PROPORCIÓN
    al desvío (|size/típico − 1| × peso Desviado); en rango suma, fuera
    resta (una banda)."""
    from core.download_quality import set_score_weights  # noqa: F401
    tipico = 500 * 1024 * 1024
    ok = score_download(_r(1, "Serie 1x01 720p.mkv", size="500 MB"), "Serie 1x01",
                        typical_size=tipico)
    poco = score_download(_r(1, "Serie 1x01 720p.mkv", size="800 MB"), "Serie 1x01",
                          typical_size=tipico)
    mucho = score_download(_r(1, "Serie 1x01 720p.mkv", size="50 MB"), "Serie 1x01",
                           typical_size=tipico)
    # 800 MB (ratio 1.6, desvío 60% → -18) resta menos que 50 MB
    # (ratio 0.1, desvío 90% → -27): proporcional, no banda fija.
    assert ok > poco > mucho
    assert ok - poco == pytest.approx(20.0)  # +2 frente a -30×0.6
    assert ok - mucho == pytest.approx(29.0)  # +2 frente a -30×0.9
    gordo = score_download(_r(1, "Serie 1x01 1080p.mkv", size="5 GB"), "Serie 1x01")
    flaco = score_download(_r(1, "Serie 1x01 1080p.mkv", size="5 MB"), "Serie 1x01")
    normal = score_download(_r(1, "Serie 1x01 1080p.mkv", size="1500 MB"), "Serie 1x01")
    assert gordo == flaco < normal


# ---- Campo único de Idioma (secciones [kind]) ----

def test_lang_box_roundtrip():
    """format → parse devuelve las mismas listas por idioma."""
    from core.download_quality import parse_lang_box, format_lang_box
    langs = {"es": ["castellano", "dual"], "vos": ["vos", "mi-marca"], "fr": ["vostfr"], "it": [],
             "de": ["ger"], "pt": [], "ca": ["vosc"]}
    parsed = parse_lang_box(format_lang_box(langs))
    assert parsed == langs


def test_lang_box_headers_case_and_labels():
    """Cabeceras insensibles a mayúsculas y con etiqueta detrás valen."""
    from core.download_quality import parse_lang_box
    parsed = parse_lang_box("[FR] Francés\nvostfr\n[It] Italiano\nita\n")
    assert parsed["fr"] == ["vostfr"]
    assert parsed["it"] == ["ita"]
    assert parsed["de"] == []


def test_lang_box_ignores_comments_unknown_and_prelude():
    """Comentarios, secciones desconocidas y líneas previas se ignoran;
    duplicados (sin importar mayúsculas) fuera."""
    from core.download_quality import parse_lang_box
    parsed = parse_lang_box(
        "suelto sin sección\n"
        "# comentario\n"
        "[xx] Desconocido\n"
        "basura\n"
        "[fr]\n"
        "vostfr\n"
        "VOSTFR\n"
        "vostfr \n")
    assert parsed["fr"] == ["vostfr"]
    for kind in ("vos", "it", "de", "pt", "ca"):
        assert parsed[kind] == []


def test_lang_box_marks_flow_into_engine():
    """Lo parseado del campo único alimenta al motor como las listas."""
    from core.download_quality import (
        parse_lang_box, set_filter_lists, is_french_content, LANG_KINDS)
    langs = parse_lang_box("[es]\ncastellano\nspanish\nspa\ndual\n[fr] Francés\nchti\n")
    set_filter_lists(langs=langs, adult=None, sample=None, scr=None,
                     exts=None)
    try:
        assert is_french_content("Serie 1x01 chti 720p.mkv")
    finally:
        set_filter_lists(langs=_default_langs(), adult=[],
                         sample=[], scr=[], exts=[])

# ── Casos reales 2026-11 (Hunter × Hunter, Lower Decks, Twilight Zone) ──

def test_capitulo_de_serie_homonima_anterior_se_excluye():
    """El ⚡ de Hunter × Hunter (2011) bajaba la de 1999."""
    n = "1x27 Hunter x Hunter Hyskoa × Curarpikt × El susurro _Castellano (1999).mp4"
    assert score_download(_r(1, n), "Hunter x Hunter 1x27", expected_year=2011) == 0.0
    # Sin año pedido no cambia nada.
    assert score_download(_r(1, n), "Hunter x Hunter 1x27") > 15


def test_capitulo_con_año_posterior_o_en_el_titulo_no_se_castiga():
    base = score_download(_r(1, "Andromeda 5x01 Spanish.avi"), "Andromeda 5x01")
    # Temporada de un año posterior al estreno: no dice nada.
    assert score_download(_r(1, "Andromeda (2004) 5x01 Spanish.avi"), "Andromeda 5x01",
                          expected_year=2000) >= base
    # Año suelto detrás de la numeración (título del capítulo): se ignora.
    assert score_download(_r(1, "Andromeda 5x01 Odisea 1984 Spanish.avi"), "Andromeda 5x01",
                          expected_year=2000) >= base - 1
    # Serie que se llama como un año.
    assert score_download(_r(1, "1923 1x01 Spanish.mkv"), "1923 1x01", expected_year=2022) > 15


def test_ingles_subtitulado_sin_castellano_es_vos():
    assert is_vos_content("Star.Trek.Lower.Decks.5x06.(English.Subs).WEBRip.1080p.by.Jonkar.(hispashare.org).mkv")
    assert is_vos_content("03x01 - [HorribleSubs] Hunter X Hunter - 137 [720p].mkv")
    # Con castellano además, no.
    assert not is_vos_content("Visionquest.1x08.Para.siempre.(Spanish.English.Subs).WEBRip.mkv")
    assert not is_vos_content("Andrómeda.2X20.El.Caballero.(Spa.Eng.Subs).Web.mkv")


def test_titulos_italianos_sin_marca_ita():
    assert is_italian_only("Hunter x Hunter - 02x01 - Offerta × E × Premura.mkv")
    assert is_italian_only("Hunter x Hunter - 02x30 - Morra Cinese x E x Debolezza.mkv")
    assert is_italian_only("Star Trek Lower Decks 5x03 Il miglior hotel esotico per i naniti (1080p).mkv")
    assert is_italian_only("1x04 - Peluche sotto copertura (Operation Plush & Cover).mkv")
    # El castellano "× Y ×" sigue valiendo.
    assert not is_italian_only("Hunter x Hunter - 01x53 - Engaño × Y × Psique.mkv")


def test_a_igualdad_gana_el_que_declara_castellano():
    sin = score_download(_r(1, "Serie 1x01 720p.mkv"), "Serie 1x01")
    con = score_download(_r(1, "Serie 1x01 720p Castellano.mkv"), "Serie 1x01")
    assert con > sin



# ── Español solo desde la lista [es] de Ajustes (sin lista fija) ──

def test_espanol_solo_cuenta_lo_que_hay_en_la_lista():
    from core.download_quality import set_filter_lists, declares_castellano_audio
    try:
        set_filter_lists(langs={"es": ["castellano"]})
        assert declares_castellano_audio("Serie 1x01 [Castellano].mkv")
        assert not declares_castellano_audio("Serie 1x01 Spanish.mkv"), "quitado de la lista: ya no cuenta"
        set_filter_lists(langs={"es": ["castellano", "cast"]})
        assert declares_castellano_audio("Serie 1x01 [Cast] 1080p.mkv"), "añadido en Ajustes: cuenta"
    finally:
        set_filter_lists(langs=_default_langs())


def test_lista_inicial_de_espanol_igual_en_config_y_motor():
    from core.download_quality import BUILTIN_LANG_MARKERS
    from config import DEFAULTS
    assert DEFAULTS["p2p_lang_es"] == BUILTIN_LANG_MARKERS["es"]
