"""
aIBechos — interfaz de línea de comandos (sin GUI).

Da acceso programático al núcleo (core/) de aIBechos sin abrir la ventana de
PySide6: pensado para que un agente/proceso que opera por SSH (sin escritorio)
pueda consultar el estado, escanear carpetas, identificar ficheros y proponer
renombrados. REUTILIZA la lógica existente de core/ (detección, clientes de
TMDB/OpenLibrary/Google Books/ComicVine, plantillas de nombre, persistencia de
sesión); no duplica nada de eso.

NUNCA se importa aquí PySide6 ni gui_qt/: el camino CLI tiene que funcionar en
una máquina sin entorno gráfico. Por eso main.py enruta a cli.run() ANTES de
tocar gui_qt (ver main.py).

Subcomandos (todos aceptan --json para salida JSON legible por máquina):

    status            versión, rutas de datos y resumen de configuración
                      (sin revelar jamás contraseñas ni claves de API)
    scan   <carpeta>  lista los ficheros multimedia/libro detectados y el tipo
    identify <fich.>  identifica un fichero y propone un nombre nuevo
    rename <carpeta>  simula (por defecto) o aplica (--apply) los renombrados
    queue             estado de la cola/sesión persistida (session.json)

Seguridad: ninguna salida ni log imprime secretos. Las claves sensibles solo
se reportan como "configurada"/"sin configurar".
"""

import argparse
import json
import sys
from pathlib import Path

# Solo core/ y config.py — NADA de gui_qt/PySide6 (ver docstring del módulo).
from core import appdirs
from core.renamer import (
    is_archive_file,
    is_book_file,
    is_comic_file,
    is_video_file,
    rename_file,
)


# ── Secretos ────────────────────────────────────────────────────────────────
#
# Claves de config cuyo VALOR no debe aparecer nunca en la salida ni en logs.
# Incluye las del llavero del sistema (config._KEYRING_KEYS) más las otras
# credenciales/claves de API que viven en config.json. Para el usuario de la
# CLI basta saber si están puestas o no, nunca su contenido.
SENSITIVE_KEYS = frozenset({
    "ftp_password",
    "ai_api_key",
    "plex_token",
    "jellyfin_api_key",
    "tmdb_api_key",
    "comicvine_api_key",
    "google_books_api_key",
    "streaming_availability_key",
    "amule_password",
})


def _is_set(value) -> bool:
    """¿Tiene *value* algo que contar como "configurado"? (str no vacío)."""
    return bool(str(value or "").strip())


# ── Carga de configuración y clientes (perezosa, inyectable en tests) ─────────

def _load_config():
    """Instancia Config (lee config.json y el llavero). Import local para no
    cargar keyring si solo se usa, p.ej., `scan`, que no lo necesita."""
    from config import Config
    return Config()


def build_clients(config) -> dict:
    """Crea los clientes de identificación a partir de *config*. Se construyen
    bajo demanda (ninguno hace red al instanciarse). Los tests inyectan un
    dict equivalente con dobles, así la CLI nunca toca la red en pruebas."""
    from core.api_client import TMDBClient
    from core.book_client import GoogleBooksClient
    from core.comicvine_client import ComicVineClient
    from core.openlibrary_client import OpenLibraryClient

    tmdb = TMDBClient(config.get("tmdb_api_key", ""))
    try:
        tmdb.set_language(config.get("language", "es-ES"))
    except Exception:
        pass
    return {
        "tmdb": tmdb,
        "openlibrary": OpenLibraryClient(),
        "book": GoogleBooksClient(config.get("google_books_api_key", "")),
        "comicvine": ComicVineClient(config.get("comicvine_api_key", "")),
    }


def _templates(config) -> dict:
    return {k: config.get(k) for k in (
        "movie_template", "anime_template", "comic_template",
        "libro_template", "tv_template")}


# ── Clasificación de ficheros ─────────────────────────────────────────────────

def classify_file(path: str) -> str:
    """Tipo que el core asigna a *path* por su extensión:
    "video" | "comic" | "ebook" | "archivo" | "otro"."""
    if is_video_file(path):
        return "video"
    if is_comic_file(path):
        return "comic"
    if is_book_file(path):          # libro que no es cómic → ebook de texto
        return "ebook"
    if is_archive_file(path):
        return "archivo"
    return "otro"


def _iter_media_files(folder: Path, recursive: bool):
    """Rutas de ficheros multimedia/libro/archivo bajo *folder*, saltando
    cualquier subcarpeta "procesados" (igual que AutoWatcher) y lo que no sea
    media. Ordenado para una salida estable."""
    it = folder.rglob("*") if recursive else folder.glob("*")
    for p in sorted(it, key=lambda x: str(x).lower()):
        if not p.is_file():
            continue
        # Saltar la carpeta de ya-procesados a cualquier profundidad, como el
        # Modo Automático (core/auto_watcher.py).
        if any(part.lower() == "procesados" for part in p.relative_to(folder).parts[:-1]):
            continue
        kind = classify_file(str(p))
        if kind == "otro":
            continue
        yield p, kind


# ── Identificación de un fichero (reutiliza core/, sin Qt) ────────────────────

def identify_path(path: str, config, clients: dict) -> dict:
    """Identifica el fichero *path* reutilizando exactamente la misma lógica
    que la pestaña Archivos y el Modo Automático, pero sin interfaz:

      - vídeo → TMDBClient.search_multi + build_media_info (core/api_client.py)
      - libro/cómic → core.book_identify.identify_book_or_comic

    Devuelve un dict JSON-serializable con lo detectado, los metadatos, la
    confianza, el nombre propuesto por las plantillas configuradas y, si algo
    falla, el motivo en "error" (nunca lanza por un fallo de identificación)."""
    from core.api_client import detect_episode, year_in_filename
    from core.renamer import build_name_for_media_info, get_extension

    p = Path(path)
    name = p.name
    ext = get_extension(path)
    is_book = is_book_file(path)
    is_comic = is_comic_file(path)

    det = detect_episode(name, is_book=is_book, is_comic=is_comic,
                         folder_hint=p.parent.name)
    out = {
        "path": str(p),
        "name": name,
        "type": classify_file(path),
        "detected": {
            "title": det.get("title", ""),
            "season": det.get("season"),
            "episode": det.get("episode"),
            "media_type": det.get("media_type"),
        },
        "media_info": None,
        "confidence": 0,
        "proposed_name": "",
        "provider": "",
        "error": None,
    }

    if is_book:
        from core.book_identify import identify_book_or_comic
        result = identify_book_or_comic(
            det, is_comic, clients.get("comicvine"), clients.get("book"),
            openlibrary_client=clients.get("openlibrary"),
            ai_fallback_enabled=config.get("ai_fallback_enabled", False),
            ai_api_key=config.get("ai_api_key", ""),
            ai_model=(config.get("ai_model", "") or "").strip())
        if result.error:
            out["error"] = result.error
            return out
        info = result.media_info
        out["confidence"] = result.confidence
        out["provider"] = result.provider
    else:
        query = det.get("title", "")
        if not query:
            out["error"] = "No se pudo detectar el nombre"
            return out
        tmdb = clients.get("tmdb")
        if not _is_set(getattr(tmdb, "api_key", "")) and not getattr(tmdb, "_cli_allow_no_key", False):
            out["error"] = "TMDB API key no configurada (ajústala en la app)"
            return out
        try:
            results = tmdb.search_multi(query, prefer_type=det.get("media_type", ""),
                                        year=year_in_filename(name))
        except Exception as e:
            out["error"] = f"Error de TMDB: {e}"
            return out
        if not results:
            out["error"] = "Sin resultados en TMDB"
            return out
        import difflib
        top = results[0]
        result_title = (top.get("name", "") or top.get("title", "")).lower()
        out["confidence"] = round(
            difflib.SequenceMatcher(None, query.lower(), result_title).ratio() * 100)
        out["provider"] = "tmdb"
        try:
            info = tmdb.build_media_info(top, season=det.get("season"), episode=det.get("episode"))
        except Exception as e:
            out["error"] = f"Error de TMDB: {e}"
            return out

    out["media_info"] = _mediainfo_summary(info)
    try:
        out["proposed_name"] = build_name_for_media_info(info, ext, _templates(config))
    except Exception as e:
        out["error"] = f"No se pudo construir el nombre: {e}"
    return out


def _mediainfo_summary(info) -> dict:
    """Resumen JSON-serializable de un MediaInfo (sin la URL del póster, que no
    aporta nada a un agente de consola)."""
    if info is None:
        return None
    g = lambda k: getattr(info, k, None)
    return {
        "tmdb_id": g("tmdb_id"),
        "media_type": g("media_type"),
        "title": g("title"),
        "original_title": g("original_title"),
        "year": g("year"),
        "season": g("season"),
        "episode": g("episode"),
        "episode_title": g("episode_title"),
        "genre_ids": list(g("genre_ids") or []),
    }


# ── Subcomandos ───────────────────────────────────────────────────────────────

def cmd_status(args) -> dict:
    from core.version import __version__

    data_dir = appdirs.app_data_dir()
    config_path = data_dir / "config.json"
    cfg = _load_config()

    # Resumen de ajustes NO sensibles (los sensibles solo como "configurado").
    settings = {
        "language": cfg.get("language", ""),
        "ftp_protocol": cfg.get("ftp_protocol", ""),
        "ftp_host": cfg.get("ftp_host", ""),
        "ftp_port": cfg.get("ftp_port", ""),
        "ftp_user": cfg.get("ftp_user", ""),
        "watch_folder": cfg.get("watch_folder", ""),
        "auto_update": bool(cfg.get("auto_update", False)),
    }
    secrets = {k: ("configurada" if _is_set(cfg.get(k, "")) else "sin configurar")
               for k in sorted(SENSITIVE_KEYS)}

    return {
        "app": "aIBechos",
        "version": __version__,
        "platform": sys.platform,
        "data_dir": str(data_dir),
        "config_path": str(config_path),
        "config_exists": config_path.exists(),
        "paths": {
            "session": str(data_dir / "session.json"),
            "upload_history": str(data_dir / "upload_history.json"),
            "auto_processed": str(data_dir / "auto_processed.json"),
            "log": str(data_dir / "app.log"),
        },
        "settings": settings,
        "credentials": secrets,
    }


def cmd_scan(args) -> dict:
    folder = Path(args.folder)
    if not folder.is_dir():
        return {"error": f"No es una carpeta: {folder}", "folder": str(folder), "files": []}

    files = []
    counts = {}
    for p, kind in _iter_media_files(folder, recursive=not args.no_recursive):
        from core.api_client import detect_episode
        det = detect_episode(p.name, is_book=is_book_file(str(p)),
                             is_comic=is_comic_file(str(p)), folder_hint=p.parent.name)
        files.append({
            "path": str(p),
            "name": p.name,
            "type": kind,
            "detected_title": det.get("title", ""),
            "season": det.get("season"),
            "episode": det.get("episode"),
            "media_type": det.get("media_type"),
        })
        counts[kind] = counts.get(kind, 0) + 1

    return {
        "folder": str(folder),
        "recursive": not args.no_recursive,
        "count": len(files),
        "counts_by_type": counts,
        "files": files,
    }


def cmd_identify(args) -> dict:
    p = Path(args.file)
    if not p.is_file():
        return {"error": f"No es un fichero: {p}", "path": str(p)}
    cfg = _load_config()
    clients = args._clients if getattr(args, "_clients", None) is not None else build_clients(cfg)
    return identify_path(str(p), cfg, clients)


def cmd_rename(args) -> dict:
    folder = Path(args.folder)
    if not folder.is_dir():
        return {"error": f"No es una carpeta: {folder}", "folder": str(folder),
                "apply": bool(args.apply), "renames": []}

    cfg = _load_config()
    clients = args._clients if getattr(args, "_clients", None) is not None else build_clients(cfg)

    renames = []
    applied = 0
    skipped = 0
    for p, kind in _iter_media_files(folder, recursive=not args.no_recursive):
        if kind == "archivo":
            # Un comprimido no se renombra: habría que extraerlo antes. Se
            # informa pero no se toca (la CLI nunca extrae nada).
            renames.append({"path": str(p), "type": kind, "new_name": "",
                            "action": "omitido", "reason": "archivo comprimido (no se renombra)"})
            skipped += 1
            continue
        info = identify_path(str(p), cfg, clients)
        new_name = info.get("proposed_name", "")
        entry = {
            "path": str(p),
            "type": kind,
            "detected_title": info.get("detected", {}).get("title", ""),
            "confidence": info.get("confidence", 0),
            "new_name": new_name,
            "action": "simulado" if not args.apply else "pendiente",
            "reason": None,
        }
        if info.get("error"):
            entry["action"] = "omitido"
            entry["reason"] = info["error"]
            skipped += 1
            renames.append(entry)
            continue
        if not new_name:
            entry["action"] = "omitido"
            entry["reason"] = "sin nombre propuesto"
            skipped += 1
            renames.append(entry)
            continue
        if new_name == p.name:
            entry["action"] = "sin_cambio"
            entry["reason"] = "el nombre ya es el propuesto"
            renames.append(entry)
            continue
        if args.apply:
            ok, msg = rename_file(str(p), new_name)
            if ok:
                entry["action"] = "renombrado"
                entry["result"] = msg
                applied += 1
            else:
                entry["action"] = "error"
                entry["reason"] = msg
        renames.append(entry)

    return {
        "folder": str(folder),
        "recursive": not args.no_recursive,
        "apply": bool(args.apply),
        "total": len(renames),
        "applied": applied,
        "skipped": skipped,
        "renames": renames,
    }


def cmd_queue(args) -> dict:
    from core.file_entry import _entries_from_dicts, _file_status_text
    from core.session_store import load_session_dicts

    data_dir = appdirs.app_data_dir()
    session_path = data_dir / "session.json"

    dicts, err = load_session_dicts(session_path)
    if err is not None:
        return {
            "available": False,
            "reason": f"session.json no se pudo leer: {err}",
            "session_path": str(session_path),
            "items": [],
        }

    entries, skipped = _entries_from_dicts(dicts)
    items = []
    by_status = {}
    for e in entries:
        st = getattr(e, "status", "") or ""
        by_status[st] = by_status.get(st, 0) + 1
        items.append({
            "path": getattr(e, "path", ""),
            "name": getattr(e, "name", ""),
            "new_name": getattr(e, "new_name", "") or "",
            "status": st,
            "status_label": _file_status_text(e),
            "confidence": getattr(e, "confidence", 0) or 0,
            "error": getattr(e, "error_msg", "") or "",
        })

    return {
        "available": True,
        "session_path": str(session_path),
        "session_exists": session_path.exists(),
        "count": len(items),
        "skipped_invalid": skipped,
        "by_status": by_status,
        "items": items,
    }


# ── Renderizado legible (cuando no se pide --json) ─────────────────────────────

def _render_text(command: str, result: dict) -> str:
    if result.get("error") and command not in ("identify",):
        return f"Error: {result['error']}"

    lines = []
    if command == "status":
        lines.append(f"aIBechos {result['version']}  ({result['platform']})")
        lines.append(f"Datos:  {result['data_dir']}")
        lines.append(f"Config: {result['config_path']}  "
                     f"({'existe' if result['config_exists'] else 'no existe'})")
        s = result["settings"]
        lines.append(f"Servidor: {s['ftp_protocol']}://{s['ftp_user'] and s['ftp_user'] + '@' or ''}"
                     f"{s['ftp_host']}:{s['ftp_port']}")
        lines.append(f"Carpeta vigilada: {s['watch_folder'] or '—'}")
        lines.append("Credenciales:")
        for k, v in result["credentials"].items():
            lines.append(f"  {k}: {v}")

    elif command == "scan":
        lines.append(f"{result['count']} fichero(s) en {result['folder']}"
                     f"{' (recursivo)' if result['recursive'] else ''}")
        if result["counts_by_type"]:
            lines.append("  " + ", ".join(f"{k}: {v}" for k, v in sorted(result["counts_by_type"].items())))
        for f in result["files"]:
            det = f["detected_title"] or "¿?"
            extra = ""
            if f["season"] is not None:
                extra = f"  {f['season']}x{f['episode']:02d}" if isinstance(f["episode"], int) else ""
            elif f["episode"] is not None:
                extra = f"  #{f['episode']}"
            lines.append(f"  [{f['type']:7}] {f['name']}  → {det}{extra}")

    elif command == "identify":
        if result.get("error"):
            return f"{result.get('name', result.get('path',''))}: ERROR — {result['error']}"
        mi = result["media_info"] or {}
        lines.append(f"{result['name']}  [{result['type']}]")
        lines.append(f"  Detectado: {result['detected']['title'] or '¿?'}")
        lines.append(f"  Identificado: {mi.get('title','')} ({mi.get('year','')})"
                     f"  [{mi.get('media_type','')}]  vía {result['provider']}"
                     f"  confianza {result['confidence']}%")
        lines.append(f"  Nombre propuesto: {result['proposed_name']}")

    elif command == "rename":
        mode = "APLICANDO" if result["apply"] else "SIMULACIÓN (usa --apply para renombrar)"
        lines.append(f"{mode} — {result['total']} fichero(s) en {result['folder']}")
        lines.append(f"  renombrados: {result['applied']}  omitidos: {result['skipped']}")
        for r in result["renames"]:
            if r["action"] in ("omitido", "error"):
                lines.append(f"  [{r['action']}] {Path(r['path']).name}  ({r.get('reason','')})")
            elif r["action"] == "sin_cambio":
                lines.append(f"  [=] {Path(r['path']).name}")
            else:
                lines.append(f"  [{r['action']}] {Path(r['path']).name}  →  {r['new_name']}")

    elif command == "queue":
        if not result.get("available"):
            return f"Cola no disponible: {result.get('reason','')}"
        lines.append(f"{result['count']} elemento(s) en la sesión  ({result['session_path']})")
        if result["by_status"]:
            lines.append("  " + ", ".join(f"{k}: {v}" for k, v in sorted(result["by_status"].items())))
        for it in result["items"]:
            lines.append(f"  [{it['status_label']:12}] {it['name']}"
                         f"{'  → ' + it['new_name'] if it['new_name'] else ''}")

    return "\n".join(lines) if lines else json.dumps(result, ensure_ascii=False)


# ── Parser y punto de entrada ─────────────────────────────────────────────────

def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="aibechos",
        description="Interfaz de línea de comandos de aIBechos (sin GUI).")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true",
                        help="salida en JSON en vez de texto legible")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("status", parents=[common],
                   help="versión, rutas y resumen de configuración")

    p_scan = sub.add_parser("scan", parents=[common],
                            help="lista los ficheros multimedia/libro de una carpeta")
    p_scan.add_argument("folder", help="carpeta a escanear")
    p_scan.add_argument("--no-recursive", action="store_true",
                        help="no entrar en subcarpetas")

    p_id = sub.add_parser("identify", parents=[common],
                          help="identifica un fichero y propone un nombre")
    p_id.add_argument("file", help="fichero a identificar")

    p_rn = sub.add_parser("rename", parents=[common],
                          help="simula (o aplica con --apply) los renombrados de una carpeta")
    p_rn.add_argument("folder", help="carpeta a renombrar")
    p_rn.add_argument("--apply", action="store_true",
                      help="RENOMBRA de verdad (por defecto es solo simulación)")
    p_rn.add_argument("--no-recursive", action="store_true",
                      help="no entrar en subcarpetas")

    sub.add_parser("queue", parents=[common],
                   help="estado de la cola/sesión persistida (session.json)")
    return parser


_DISPATCH = {
    "status": cmd_status,
    "scan": cmd_scan,
    "identify": cmd_identify,
    "rename": cmd_rename,
    "queue": cmd_queue,
}


def run(argv=None) -> int:
    """Punto de entrada de la CLI. *argv*: argumentos SIN el "--cli" ni el
    nombre del programa. Devuelve el código de salida del proceso."""
    # La consola de Windows suele ser cp1252 y revienta al imprimir "→"/"—" o
    # cualquier título con acentos; forzamos UTF-8 para que un agente por SSH
    # reciba siempre texto/JSON válido. Defensivo: bajo pytest stdout no es un
    # TextIOWrapper y no expone reconfigure().
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        result = _DISPATCH[args.command](args)
    except Exception as e:      # jamás una traza cruda al agente que llama
        result = {"error": f"{type(e).__name__}: {e}"}

    if getattr(args, "json", False):
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(_render_text(args.command, result))

    return 1 if result.get("error") else 0


if __name__ == "__main__":
    sys.exit(run())
