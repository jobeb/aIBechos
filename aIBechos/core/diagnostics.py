"""Diagnóstico de conectividad: comprueba de un vistazo si responden los
servicios de los que depende la app (TMDB, el servidor FTP/SFTP, Jellyfin,
Plex y aMule) y por qué fallan, en vez de tener que deducirlo del log.

Las comprobaciones son funciones puras: reciben *callables* ya montados (quien
las llama inyecta el cliente real o uno falso en los tests), hacen UNA cosa y
nunca lanzan -- devuelven siempre un DiagResult. status: "ok" (responde),
"fail" (configurado pero no responde) o "skip" (no configurado / desactivado)."""

from __future__ import annotations

from typing import Callable, NamedTuple, Optional

from core.fmt import fmt_size


class DiagResult(NamedTuple):
    name: str
    status: str      # "ok" | "fail" | "skip"
    detail: str


def _fail(name: str, exc: Exception) -> DiagResult:
    return DiagResult(name, "fail", str(exc)[:160] or exc.__class__.__name__)


def check_tmdb(search_fn: Callable[[str], list]) -> DiagResult:
    """*search_fn* es una búsqueda TMDB (p. ej. tmdb.search_multi)."""
    try:
        res = search_fn("Matrix") or []
    except Exception as e:
        return _fail("TMDB", e)
    if res:
        return DiagResult("TMDB", "ok", f"responde ({len(res)} resultados de prueba)")
    return DiagResult("TMDB", "fail", "conecta pero no devuelve resultados (¿API key inválida?)")


def check_ftp(enabled: bool, protocol: str,
              connect_fn: Callable[[], tuple]) -> DiagResult:
    """*connect_fn* devuelve (ok: bool, detalle: str, libre: int|None).
    Normalmente conecta, pide el espacio libre y desconecta."""
    name = f"Servidor ({(protocol or 'ftp').upper()})"
    if not enabled:
        return DiagResult(name, "skip", "sin host configurado")
    try:
        ok, detail, free = connect_fn()
    except Exception as e:
        return _fail(name, e)
    if not ok:
        return DiagResult(name, "fail", detail or "no se pudo conectar")
    if free is not None:
        return DiagResult(name, "ok", f"conecta -- {fmt_size(free)} libres")
    return DiagResult(name, "ok", "conecta (espacio libre no disponible)")


def check_media_server(name: str, enabled: bool,
                       list_fn: Callable[[], Optional[list]]) -> DiagResult:
    """Jellyfin/Plex: *list_fn* devuelve la lista de series (None si falla la
    petición, igual que get_jellyfin_series/get_plex_series)."""
    if not enabled:
        return DiagResult(name, "skip", "desactivado")
    try:
        series = list_fn()
    except Exception as e:
        return _fail(name, e)
    if series is None:
        return DiagResult(name, "fail", "no responde (host/clave/servidor caído)")
    return DiagResult(name, "ok", f"responde ({len(series)} series)")


def check_amule(enabled: bool, open_ec_fn: Callable[[], object]) -> DiagResult:
    """*open_ec_fn* abre una conexión EC y devuelve el cliente o None."""
    if not enabled:
        return DiagResult("aMule (EC)", "skip", "sin host configurado")
    try:
        ec = open_ec_fn()
    except Exception as e:
        return _fail("aMule (EC)", e)
    if ec is None:
        return DiagResult("aMule (EC)", "fail", "no responde (host/puerto/contraseña EC)")
    try:
        ec.close()
    except Exception:
        pass
    return DiagResult("aMule (EC)", "ok", "conecta")


def worst_status(results) -> str:
    """Resumen global: 'fail' si algo falla, si no 'ok' (los 'skip' no cuentan
    como problema). Vacío si no hay ninguna comprobación."""
    statuses = [r.status for r in results]
    if "fail" in statuses:
        return "fail"
    if "ok" in statuses:
        return "ok"
    return "skip"
