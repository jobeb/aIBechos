"""Centro de actividad: ¿qué está haciendo la app ahora mismo?

Reúne en una sola lista lo que hoy vive repartido y, en buena parte, invisible:
las subidas en curso, el estado del autocompletado (⚡) de cada serie
(descargando, atascado probando alternativa, esperando doblaje al castellano o
esperando el próximo reintento con su cuenta atrás), las (pre)solicitudes de la
web y las tareas de fondo del sistema (vigilante de carpeta, escaneo de
episodios, sincronización de visionado, liberar espacio, comprobación de
doblaje, prioridad en aMule, datos compartidos). La cola cruda de aMule ya se ve
en la pestaña Descargas; esto es la vista de alto nivel.

Funciones puras (sin Qt, sin red): reciben los mapas/estado ya leídos y
devuelven filas listas para pintar. El cableado con el host está en
core/app_activity.py.
"""

from core import auto_complete_state

# Tipo de fila (kind)
UPLOAD = "upload"
DOWNLOAD = "download"
STUCK = "stuck"
BLOCKED = "blocked"
RETRY = "retry"
REQUEST = "request"
SYSTEM = "system"

ICON = {UPLOAD: "⬆", DOWNLOAD: "⬇", STUCK: "🔁", BLOCKED: "⏸",
        RETRY: "⏳", REQUEST: "🌐", SYSTEM: "•"}


def episode_label(series: str, season, episode) -> str:
    """"Dandadan 2x05" a partir de serie, temporada y episodio (acepta str o
    int; si no son números, los deja tal cual)."""
    try:
        return f"{series} {int(season)}x{int(episode):02d}"
    except (TypeError, ValueError):
        return f"{series} {season}x{episode}"


def fmt_countdown(secs) -> str:
    """Segundos -> "14 min", "1 h 03 min", "45 s", o "ya toca" si <= 0."""
    try:
        secs = int(secs)
    except (TypeError, ValueError):
        return "ya toca"
    if secs <= 0:
        return "ya toca"
    h, rem = divmod(secs, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h} h {m:02d} min"
    if m:
        return f"{m} min"
    return f"{s} s"


# A partir de cuántos episodios de una serie en la misma fase (esperando doblaje
# o esperando reintento) se colapsan en una sola fila resumen, para que una serie
# con decenas de huecos no inunde la lista (real: Los Green, ~130 sin doblaje).
_COLLAPSE_AT = 4


def _row(kind, label, phase, detail="", progress=None,
         series=None, tmdb_id=None, season=None, episode=None, count=1) -> dict:
    return {"kind": kind, "icon": ICON.get(kind, "•"), "label": label,
            "phase": phase, "detail": detail, "progress": progress,
            "series": series, "tmdb_id": tmdb_id, "season": season,
            "episode": episode, "count": count}


def _span(eps) -> str:
    """Rango "1x05–4x36" de una lista de (season_str, ep_str)."""
    try:
        order = sorted(eps, key=lambda se: (int(se[0]), int(se[1])))
    except (TypeError, ValueError):
        order = sorted(eps)
    if not order:
        return ""
    a = f"{int(order[0][0])}x{int(order[0][1]):02d}"
    if len(order) == 1:
        return a
    return f"{a}–{int(order[-1][0])}x{int(order[-1][1]):02d}"


def build_system_rows(items) -> list:
    """Tareas de fondo del sistema (no atadas a una serie concreta).

    *items*: lista de dicts {"icon", "label", "phase", "detail"} que el host ya
    decidió (vigilante, escaneo, sincronización, limpieza, doblaje, prioridad,
    datos compartidos)."""
    rows = []
    seen = set()
    for it in items or []:
        key = (it.get("icon", ""), it.get("label", ""), it.get("phase", ""), it.get("detail", ""))
        if key in seen:
            continue   # colapsa tareas iguales en curso a la vez (varios push de datos compartidos)
        seen.add(key)
        r = _row(SYSTEM, it.get("label", ""), it.get("phase", ""),
                 detail=it.get("detail", ""))
        if it.get("icon"):
            r["icon"] = it["icon"]
        rows.append(r)
    return rows


def build_upload_rows(uploads) -> list:
    """Filas de las subidas en curso.

    *uploads*: lista de dicts {"label", "status", "progress"} con status
    "subiendo" o "en_cola" (lo que el host saca de self.files)."""
    rows = []
    for u in uploads or []:
        st = u.get("status")
        prog = u.get("progress")
        phase = "Subiendo" if st == "subiendo" else "En cola para subir"
        detail = f"{float(prog or 0) * 100:.0f}%" if st == "subiendo" and prog else ""
        rows.append(_row(UPLOAD, u.get("label", ""), phase, detail=detail,
                         progress=prog))
    return rows


def build_request_rows(requests, me="") -> list:
    """Filas de las (pre)solicitudes de la web en curso.

    *requests*: lista de entradas (dicts) de la cola compartida con status
    pending/claimed/downloading/waiting. *me*: nombre de este equipo, para
    marcar "la tienes tú"."""
    _PHASE = {
        "pending": "Pendiente de que un equipo la coja",
        "claimed": "Reclamada",
        "downloading": "Descargando (solicitud web)",
        "waiting": "En espera · sin fuentes todavía",
    }
    rows = []
    for e in requests or []:
        if not isinstance(e, dict):
            continue
        status = e.get("status")
        phase = _PHASE.get(status)
        if phase is None:
            continue
        title = e.get("title") or "(sin título)"
        if e.get("media_type") == "tv" and e.get("season") is not None and e.get("episode") is not None:
            label = episode_label(title, e.get("season"), e.get("episode"))
        else:
            label = title
        who = (e.get("claimed_by") or "").strip()
        if who:
            detail = "la tienes tú" if me and who == me else f"la tiene {who}"
        else:
            detail = ""
        rows.append(_row(REQUEST, label, phase, detail=detail))
    return rows


def build_auto_rows(*, auto_series, series_names, retries_map, unstuck_map,
                    amule_queue, now, blocked_eps=None) -> list:
    """Filas del autocompletado (⚡) de cada serie activa.

    - *auto_series*: iterable de tmdb_id (str o int) con el rayo puesto.
    - *series_names*: {tmdb_id_str: nombre}.
    - *retries_map*: config "missing_ep_auto_retries".
    - *unstuck_map*: config "missing_ep_auto_downloads".
    - *amule_queue*: {hash_hex: item} si se pudo leer la cola de aMule, o None.
    - *now*: epoch actual.
    - *blocked_eps*: set de (tmdb_str, season_str, ep_str) sin doblaje ES
      confirmado: en vez de un reintento (que nunca llegará mientras no se
      permita bajar sin doblar), se muestran como "esperando doblaje".
    """
    rows = []
    q = amule_queue or {}
    have_queue = amule_queue is not None
    blocked = blocked_eps or set()
    for tid in sorted((str(t) for t in auto_series)):
        name = series_names.get(tid) or f"Serie {tid}"
        done = set()   # (season_str, ep_str) ya mostrados como descarga

        for s_str, eps in sorted((unstuck_map.get(tid) or {}).items()):
            for ep_str, rec in sorted((eps or {}).items()):
                ph = rec.get("primary_hash") or ""
                ah = rec.get("alt_hash") or ""
                item = (q.get(ph) if ph else None) or (q.get(ah) if ah else None)
                tries = int(rec.get("stuck_tries", 0) or 0)
                label = episode_label(name, s_str, ep_str)
                if item is not None:
                    pct = float(item.get("percent", 0) or 0)
                    prog = max(0.0, min(1.0, pct / 100.0))
                    if tries > 0 and ah and q.get(ah) is not None:
                        rows.append(_row(STUCK, label,
                                         "Atascado · probando alternativa",
                                         detail=f"intento {tries} · {pct:.0f}%",
                                         progress=prog, series=name, tmdb_id=tid,
                                         season=s_str, episode=ep_str))
                    else:
                        rows.append(_row(DOWNLOAD, label, "Descargando",
                                         detail=f"{pct:.0f}%", progress=prog,
                                         series=name, tmdb_id=tid,
                                         season=s_str, episode=ep_str))
                    done.add((s_str, ep_str))
                elif not have_queue:
                    rows.append(_row(DOWNLOAD, label, "Descargando",
                                     detail="(sin datos de aMule)",
                                     series=name, tmdb_id=tid,
                                     season=s_str, episode=ep_str))
                    done.add((s_str, ep_str))
                # Si la cola se leyó y el hash no está, la descarga terminó o
                # se borró: no es actividad en curso, no se muestra.

        blocked_eps_here = []       # (s_str, ep_str) sin doblaje
        retry_eps = []              # (s_str, ep_str, at) esperando reintento
        for s_str, eps in sorted((retries_map.get(tid) or {}).items()):
            for ep_str, rec in sorted((eps or {}).items()):
                if (s_str, ep_str) in done:
                    continue
                if (tid, s_str, ep_str) in blocked:
                    blocked_eps_here.append((s_str, ep_str))
                    continue
                tries = int(rec.get("tries", 1) or 1)
                ts = float(rec.get("ts", 0) or 0)
                retry_eps.append((s_str, ep_str, ts + auto_complete_state.retry_wait_for(tries)))

        # Esperando doblaje: pocos -> uno por episodio; muchos -> fila resumen.
        if len(blocked_eps_here) >= _COLLAPSE_AT:
            rows.append(_row(BLOCKED, name, "Esperando doblaje al castellano",
                             detail=f"{len(blocked_eps_here)} episodios ({_span(blocked_eps_here)})",
                             series=name, tmdb_id=tid, count=len(blocked_eps_here)))
        else:
            for s_str, ep_str in blocked_eps_here:
                rows.append(_row(BLOCKED, episode_label(name, s_str, ep_str),
                                 "Esperando doblaje al castellano",
                                 detail="no se descarga sin doblaje confirmado",
                                 series=name, tmdb_id=tid, season=s_str, episode=ep_str))

        # Esperando reintento: igual, con la cuenta atrás del más próximo.
        if len(retry_eps) >= _COLLAPSE_AT:
            soonest = min(at for _s, _e, at in retry_eps)
            rows.append(_row(RETRY, name, "Sin fuentes · esperando reintento",
                             detail=f"{len(retry_eps)} episodios · próximo {fmt_countdown(soonest - now)}",
                             series=name, tmdb_id=tid, count=len(retry_eps)))
        else:
            for s_str, ep_str, at in retry_eps:
                rows.append(_row(RETRY, episode_label(name, s_str, ep_str),
                                 "Sin fuentes · esperando reintento",
                                 detail=f"próximo intento {fmt_countdown(at - now)}",
                                 series=name, tmdb_id=tid, season=s_str, episode=ep_str))
    return rows


def summarize(rows, n_auto_series: int) -> str:
    """Resumen de una línea para la cabecera del Centro de actividad."""
    n_up = sum(1 for r in rows if r["kind"] == UPLOAD)
    n_dl = sum(1 for r in rows if r["kind"] in (DOWNLOAD, STUCK))
    # blocked/retry pueden venir colapsados por serie: cuentan episodios (count).
    n_bl = sum(r.get("count", 1) for r in rows if r["kind"] == BLOCKED)
    n_rt = sum(r.get("count", 1) for r in rows if r["kind"] == RETRY)
    n_rq = sum(1 for r in rows if r["kind"] == REQUEST)
    parts = [f"{n_auto_series} serie(s) en autocompletado ⚡"]
    if n_dl:
        parts.append(f"{n_dl} descargando")
    if n_rq:
        parts.append(f"{n_rq} solicitud(es) web")
    if n_bl:
        parts.append(f"{n_bl} esperando doblaje")
    if n_rt:
        parts.append(f"{n_rt} esperando reintento")
    if n_up:
        parts.append(f"{n_up} subiendo")
    if not (n_dl or n_rq or n_bl or n_rt or n_up):
        parts.append("nada en curso ahora mismo")
    return " · ".join(parts)
