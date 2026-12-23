"""Panel de diagnóstico: lanza las comprobaciones de core/diagnostics.py con
los clientes reales de la app y las informa a la interfaz. Mixin que hereda
QtAppCore (ver gui_qt/core_host.py). La lógica de cada comprobación (y qué
cuenta como ok/fail/skip) vive en core/diagnostics.py, aquí solo se monta el
cliente real de cada servicio."""

import threading

from core import diagnostics as diag
from core.applog import get_logger

_log = get_logger("aIBechos.gui", "app.log")


class DiagnosticsMixin:

    def _run_diagnostics(self, on_each=None, on_done=None) -> None:
        """Lanza el diagnóstico en segundo plano. *on_each(result)* se llama en
        el hilo de la GUI por cada comprobación terminada; *on_done(results)*
        al acabar todas. Pensado para el botón de Ajustes."""
        def worker():
            results = []
            for check in (self._diag_single_tmdb, self._diag_single_ftp,
                          self._diag_single_jellyfin, self._diag_single_plex,
                          self._diag_single_amule):
                try:
                    r = check()
                except Exception as e:   # nunca debería: las checks ya atrapan
                    _log.warning("Diagnóstico: fallo inesperado en %s: %s", check.__name__, e)
                    continue
                results.append(r)
                if on_each is not None:
                    self.after(0, lambda res=r: on_each(res))
            if on_done is not None:
                self.after(0, lambda rs=list(results): on_done(rs))
        threading.Thread(target=worker, daemon=True, name="diagnostics").start()

    # Una comprobación por método para poder informar de cada una en cuanto
    # termina (barra de progreso viva), reutilizando el montaje de _diag_checks.
    def _diag_single_tmdb(self):
        return diag.check_tmdb(self.tmdb.search_multi)

    def _diag_single_ftp(self):
        cfg = self.config_data

        def _ftp_probe():
            # El test existe justo para probar credenciales: soltar el pestillo
            # anti-baneo para que conecte de verdad (si fallan, se rearma solo).
            try:
                self.ctx.clear_ftp_auth_block()
            except Exception:
                pass
            client = self._new_ftp_client()
            ok, msg = client.connect(cfg.get("ftp_host", ""), cfg.get("ftp_port", 21),
                                     cfg.get("ftp_user", ""), cfg.get("ftp_password", ""),
                                     bool(cfg.get("ftp_use_tls", False)))
            try:
                free = client.get_free_space() if ok else None
            finally:
                try:
                    client.disconnect()
                except Exception:
                    pass
            return ok, msg, free
        return diag.check_ftp(bool(cfg.get("ftp_host", "")), cfg.get("ftp_protocol", "ftp"), _ftp_probe)

    def _diag_single_jellyfin(self):
        from core.media_server_refresh import get_jellyfin_series
        cfg = self.config_data
        return diag.check_media_server(
            "Jellyfin", bool(cfg.get("jellyfin_enabled")),
            lambda: get_jellyfin_series(cfg.get("jellyfin_host", ""), cfg.get("jellyfin_api_key", "")))

    def _diag_single_plex(self):
        from core.media_server_refresh import get_plex_series
        cfg = self.config_data
        return diag.check_media_server(
            "Plex", bool(cfg.get("plex_enabled")),
            lambda: get_plex_series(cfg.get("plex_host", ""), cfg.get("plex_token", "")))

    def _diag_single_amule(self):
        cfg = self.config_data

        def _open_ec():
            with self._amule_ec_lock:
                return self._downloads_open_ec()
        return diag.check_amule(bool(cfg.get("amule_host", "")), _open_ec)
