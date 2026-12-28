import core.learned_terms as lt


def _isolated(monkeypatch, tmp_path):
    monkeypatch.setattr(lt, "app_data_dir", lambda: tmp_path)
    lt._reset_cache_for_tests()
    return lt


def test_load_returns_empty_when_no_file(tmp_path, monkeypatch):
    mod = _isolated(monkeypatch, tmp_path)
    assert mod.load_learned_terms() == []


def test_add_and_persist(tmp_path, monkeypatch):
    mod = _isolated(monkeypatch, tmp_path)
    result = mod.add_learned_terms(["DSNYP", "HMAX"])
    assert result == ["DSNYP", "HMAX"]

    # Otra "sesion" (cache reiniciada) debe leer lo mismo desde disco
    mod._reset_cache_for_tests()
    assert mod.load_learned_terms() == ["DSNYP", "HMAX"]


def test_add_deduplicates_case_insensitive(tmp_path, monkeypatch):
    mod = _isolated(monkeypatch, tmp_path)
    mod.add_learned_terms(["DSNYP"])
    result = mod.add_learned_terms(["dsnyp", "HMAX"])
    assert result == ["DSNYP", "HMAX"]


def test_add_filters_stray_file_extensions(tmp_path, monkeypatch):
    mod = _isolated(monkeypatch, tmp_path)
    result = mod.add_learned_terms(["DSNYP", ".mkv", ".mp4", ""])
    assert result == ["DSNYP"]


def test_add_ignores_blank_tokens(tmp_path, monkeypatch):
    mod = _isolated(monkeypatch, tmp_path)
    result = mod.add_learned_terms(["  ", "HMAX"])
    assert result == ["HMAX"]


def test_add_rejects_tokens_shorter_than_three_chars(tmp_path, monkeypatch):
    # Bug real: la IA aprendió "LA" como termino basura -- al usarse como
    # \b(LA)\b insensible a mayúsculas, truncaba el título de CUALQUIER
    # archivo futuro con esa palabra suelta (p.ej. "Avatar LA Busqueda"
    # quedaba en solo "Avatar"). Un token de 1-2 letras es demasiado
    # genérico para aprenderse sin revisión humana.
    mod = _isolated(monkeypatch, tmp_path)
    result = mod.add_learned_terms(["LA", "X", "AC3", "DSNYP"])
    assert result == ["AC3", "DSNYP"]


def test_remove_learned_term(tmp_path, monkeypatch):
    mod = _isolated(monkeypatch, tmp_path)
    mod.add_learned_terms(["DSNYP", "HMAX", "RUIDO"])
    result = mod.remove_learned_term("HMAX")
    assert result == ["DSNYP", "RUIDO"]

    mod._reset_cache_for_tests()
    assert mod.load_learned_terms() == ["DSNYP", "RUIDO"]


def test_remove_learned_term_case_insensitive(tmp_path, monkeypatch):
    mod = _isolated(monkeypatch, tmp_path)
    mod.add_learned_terms(["DSNYP"])
    result = mod.remove_learned_term("dsnyp")
    assert result == []


def test_remove_nonexistent_term_is_a_noop(tmp_path, monkeypatch):
    mod = _isolated(monkeypatch, tmp_path)
    mod.add_learned_terms(["DSNYP"])
    result = mod.remove_learned_term("NoExiste")
    assert result == ["DSNYP"]


def test_set_learned_terms_replaces_everything(tmp_path, monkeypatch):
    mod = _isolated(monkeypatch, tmp_path)
    mod.add_learned_terms(["Viejo1", "Viejo2"])
    result = mod.set_learned_terms(["Nuevo1", "Nuevo2"])
    assert result == ["Nuevo1", "Nuevo2"]

    mod._reset_cache_for_tests()
    assert mod.load_learned_terms() == ["Nuevo1", "Nuevo2"]


def test_set_learned_terms_deduplicates_and_ignores_blanks(tmp_path, monkeypatch):
    mod = _isolated(monkeypatch, tmp_path)
    result = mod.set_learned_terms(["Web-Dl", "web-dl", "  ", "x264"])
    assert result == ["Web-Dl", "x264"]


def test_set_learned_terms_empty_list_clears_everything(tmp_path, monkeypatch):
    mod = _isolated(monkeypatch, tmp_path)
    mod.add_learned_terms(["HMAX"])
    result = mod.set_learned_terms([])
    assert result == []


def test_rejects_dangerous_words_keeps_technical_markers(tmp_path, monkeypatch):
    # El bug real: la IA aprendió "del" (de "Fin del Examen") y "Michael"/
    # "Jordan"/"Chicago"/"Bulls" (de un documental), y al aplicarse como
    # \b(palabra)\b a TODOS los títulos truncaban cualquiera que las llevara
    # -- "El Jinete Del Dragon" se quedaba en "El Jinete" y se identificaba
    # como "El jinete" (1954). Una palabra normal, un nombre propio, un
    # idioma o una frase de título NO deben aprenderse; un marcador técnico
    # de verdad (lleva cifra, separador de formato o es sigla) sí.
    mod = _isolated(monkeypatch, tmp_path)
    peligrosos = ["del", "the", "los", "por", "Fin", "English", "Castellano",
                  "Michael", "Jordan", "Menta", "Examen", "El.Paraíso.Perdido"]
    tecnicos = ["1080p", "x265-EAC3", "WEB-DL", "DSNYP", "H265-EAC3"]
    result = mod.add_learned_terms(peligrosos + tecnicos)
    assert result == tecnicos
    for mala in peligrosos:
        assert not mod.is_learnable_junk(mala), mala
    for buena in tecnicos:
        assert mod.is_learnable_junk(buena), buena
