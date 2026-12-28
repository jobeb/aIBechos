"""
Términos "basura" (calidad, codec, créditos de subida...) aprendidos del
fallback de IA (ver core/ai_title_fallback.py) cuando la detección local no
encuentra resultados en TMDB. Se guardan aquí para que la próxima vez que
aparezca ese mismo término, se reconozca solo — sin volver a llamar a la IA.
"""

import json
import re
import unicodedata

from core.appdirs import app_data_dir
from core.atomic_write import write_json_atomic

_FILENAME = "learned_junk_terms.json"
_cache: list[str] | None = None

# Palabras que NUNCA deben aprenderse como "basura": aplicadas a TODOS los
# títulos futuros como \b(termino)\b insensible a mayúsculas (ver
# core/api_client.py::_learned_junk_pattern), un artículo/preposición o el
# nombre de un idioma truncaría el título de cualquier archivo que lo lleve.
# Bug real: la IA aprendió "del" (de "Fin del Examen") y a partir de ahí
# "El Jinete Del Dragon" se quedaba en "El Jinete" -> se identificaba como
# "El jinete" (1954). Igual de dañinos son los nombres de idioma ("English",
# "Castellano"...), que además YA están en JUNK_MARKERS (estáticos). Sin
# acentos y en minúsculas: la comprobación normaliza antes de comparar.
_JUNK_STOPWORDS = {
    # Español: artículos, preposiciones, conjunciones, pronombres, comunes
    "de", "del", "la", "el", "lo", "los", "las", "un", "una", "unos", "unas",
    "al", "a", "y", "o", "u", "e", "en", "con", "por", "para", "sin", "sobre",
    "entre", "hasta", "desde", "su", "sus", "mi", "mis", "tu", "tus", "se", "le",
    "les", "me", "te", "nos", "que", "como", "cual", "quien", "donde", "cuando",
    "mas", "muy", "ni", "si", "no", "es", "son", "era", "fue", "ser", "fin",
    "parte", "vol", "esta", "este", "esto", "esa", "ese", "eso", "sus",
    # Inglés
    "the", "of", "and", "to", "in", "on", "for", "with", "by", "at", "from",
    "is", "it", "this", "that", "as", "or", "an", "my", "we", "you", "part",
    "vol", "chapter", "season", "episode",
    # Idiomas / marcadores de audio-subtítulo (ya cubiertos por JUNK_MARKERS,
    # nunca deben colarse como palabra aprendida)
    "english", "spanish", "castellano", "espanol", "latino", "ingles",
    "frances", "aleman", "italiano", "catalan", "gallego", "euskera",
    "portugues", "japones", "coreano", "chino", "ruso", "dual", "sub", "subs",
    "subtitulos", "subtitulado", "subtitulada", "vose", "vosi", "vo", "audio",
    "hdtv", "fullhd", "webrip", "bdrip", "dvdrip", "web",
}


def _norm(text: str) -> str:
    """minúsculas sin acentos, para comparar con _JUNK_STOPWORDS."""
    t = unicodedata.normalize("NFKD", text or "")
    return "".join(c for c in t if not unicodedata.combining(c)).lower()


def is_learnable_junk(term: str) -> bool:
    """¿Es seguro aprender *term* como término basura? Rechaza lo que podría
    truncar títulos reales (ver _JUNK_STOPWORDS): tokens de 1-2 letras,
    extensiones coladas, palabras vedadas (artículos, preposiciones, idiomas)
    y frases de varias palabras alfabéticas sin ningún dígito (p.ej.
    "El.Paraíso.Perdido", que es parte de un título, no un marcador técnico).
    Un marcador de verdad (1080p, x265-EAC3, WEB-DL, DSNYP...) sí pasa."""
    t = (term or "").strip()
    if len(t) < 3:
        return False
    if re.fullmatch(r"\.[a-zA-Z0-9]{2,4}", t):   # extensión colada (".mkv"...)
        return False
    edged = _norm(t).strip(" .,:;!¡¿?()[]{}_-\"'")
    if not edged:
        return False
    if edged in _JUNK_STOPWORDS:
        return False
    # Frase de 2+ palabras alfabéticas sin dígitos = casi seguro parte de un
    # título, no un marcador técnico (que suele llevar cifras: x264, 1080p...).
    parts = [p for p in re.split(r"[\s.]+", edged) if p]
    if len(parts) >= 2 and not any(any(c.isdigit() for c in p) for p in parts):
        return False
    # Debe PARECER técnico: lleva un dígito (1080p, x265, DD5.1), un separador
    # de formato (WEB-DL, x265-EAC3), o es una sigla en mayúsculas (DSNP,
    # VOSE, HMAX). Una palabra normal -- aunque sea un nombre propio como
    # "Michael" o un apellido de uploader como "Legan" -- NO se aprende: se
    # aplicaría a TODOS los títulos como \b(palabra)\b y truncaría cualquiera
    # que la contenga ("Michael" partiría "Michael Clayton"). Los créditos de
    # subida y los grupos (by X, "(Grupo)", "[Grupo]") ya los quita
    # JUNK_PATTERNS en core/api_client.py, así que no se pierde nada útil.
    has_digit = any(c.isdigit() for c in t)
    has_sep = any(c in "-+/" for c in t)
    is_acronym = t.isupper() and sum(c.isalpha() for c in t) >= 3
    if not (has_digit or has_sep or is_acronym):
        return False
    return True


def _path():
    return app_data_dir() / _FILENAME


def _read_from_disk() -> list[str]:
    path = _path()
    if not path.exists():
        return []
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return [t for t in data if isinstance(t, str)] if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def load_learned_terms() -> list[str]:
    global _cache
    if _cache is None:
        _cache = _read_from_disk()
    return list(_cache)


def safe_learned_terms() -> list[str]:
    """load_learned_terms() quitando los que NO se deberían haber aprendido
    (ver is_learnable_junk) -- defensa en la LECTURA: aunque el fichero
    llegara envenenado (versión anterior, copia importada), un término
    peligroso como "del" no truncará ningún título. core/api_client.py usa
    esta, no load_learned_terms, para construir el patrón de limpieza."""
    return [t for t in load_learned_terms() if is_learnable_junk(t)]


def _save(terms: list[str]) -> None:
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json_atomic(path, terms)


def add_learned_terms(new_tokens: list[str]) -> list[str]:
    """Añade tokens nuevos (sin duplicar y descartando ruido obvio como
    extensiones de archivo coladas por error) y los persiste. Devuelve la
    lista completa resultante.

    Los tokens de menos de 3 caracteres se descartan -- bug real: la IA
    aprendió "LA" como término basura (probablemente de un marcador de
    idioma pegado, p.ej. "...LAT.mkv"), y como los términos aprendidos se
    usan como \\b(termino)\\b insensible a mayúsculas (ver
    core/api_client.py::_learned_junk_pattern), "LA" cortaba el título de
    CUALQUIER archivo futuro que contuviera esa palabra suelta -- p.ej.
    "Avatar LA Busqueda" se quedaba truncado en solo "Avatar", con
    consecuencias serias (serie equivocada al buscar). Un término de 1-2
    letras es casi siempre demasiado genérico para ser un marcador técnico
    de verdad; los de 3+ (p.ej. "TS", "NF" YA están en la lista estática
    JUNK_MARKERS, revisada a mano, no aquí) tienen muchas menos
    probabilidades de coincidir por casualidad con parte de un título."""
    existing = load_learned_terms()
    existing_lower = {t.lower() for t in existing}
    for tok in new_tokens or []:
        tok = (tok or "").strip()
        if not tok:
            continue
        if not is_learnable_junk(tok):   # <3 chars, extensión, palabra vedada, frase...
            continue
        if tok.lower() in existing_lower:
            continue
        existing.append(tok)
        existing_lower.add(tok.lower())
    global _cache
    _cache = existing
    _save(existing)
    return existing


def set_learned_terms(terms: list[str]) -> list[str]:
    """Reemplaza la lista entera (usado al importar una copia de seguridad
    de la configuración) -- a diferencia de add_learned_terms, no fusiona
    con lo que ya hubiera, deja exactamente lo que se pase aquí."""
    cleaned = []
    seen_lower = set()
    for tok in terms or []:
        tok = (tok or "").strip()
        # También al importar: una copia de seguridad vieja pudo guardar
        # términos peligrosos ("del"...) antes de esta criba (ver
        # is_learnable_junk) -- no se reintroducen.
        if not tok or tok.lower() in seen_lower or not is_learnable_junk(tok):
            continue
        cleaned.append(tok)
        seen_lower.add(tok.lower())
    global _cache
    _cache = cleaned
    _save(cleaned)
    return cleaned


def remove_learned_term(term: str) -> list[str]:
    """Quita un término aprendido (p.ej. si resultó ser un error de la IA
    y forma parte de algún título real). Devuelve la lista resultante."""
    existing = load_learned_terms()
    remaining = [t for t in existing if t.lower() != (term or "").strip().lower()]
    global _cache
    _cache = remaining
    _save(remaining)
    return remaining


def _reset_cache_for_tests() -> None:
    global _cache
    _cache = None
