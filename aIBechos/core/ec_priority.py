"""Prioridad de la búsqueda MANUAL de aMule sobre las automáticas.

aMule mantiene UN solo estado de búsqueda: cuando una búsqueda automática
(autocompletado, solicitudes, Recomendado, Adelgazar...) lanza su propio
``iter_search``, BORRA en aMule los resultados de la búsqueda manual que el
usuario acaba de hacer. Al pulsar "Descargar", aMule resuelve el resultado
contra su lista de búsqueda ACTUAL (``EC_OP_DOWNLOAD_SEARCH_RESULT``), ya no
encuentra ese hash y rechaza la descarga -- síntoma: "busco, y al descargar ya
no se puede porque hay otra búsqueda por detrás".

Esto NO cambia el lock (sigue siendo el único ``EC_LOCK`` que serializa todo);
solo añade una cortesía: la pestaña Descargas marca actividad manual al buscar,
ver resultados y descargar, y las búsquedas de fondo esperan a que pase la
ventana de gracia antes de tocar aMule. Si la ventana se alarga demasiado (el
usuario no para de buscar), la de fondo acaba cediendo al revés tras un tope,
para que el autocompletado no se quede sin turno nunca.
"""

from __future__ import annotations

import threading
import time

#: Segundos que la búsqueda manual conserva prioridad tras la última actividad
#: (buscar, recibir resultados o pulsar descargar). Cubre el rato que el
#: usuario tarda en mirar los resultados y decidir.
MANUAL_GUARD_S = 150.0

#: Tope que una búsqueda de FONDO espera a que termine la ventana manual antes
#: de rendirse y seguir igualmente (si no, con búsquedas manuales encadenadas
#: el autocompletado no bajaría nunca).
BG_MAX_WAIT_S = 150.0


class ManualSearchPriority:
    """Ventana de gracia de la búsqueda manual, compartida por toda la app."""

    def __init__(self):
        self._until = 0.0
        self._bg = 0           # búsquedas de fondo tocando aMule ahora mismo
        self._lock = threading.Lock()

    def enter_background(self) -> None:
        """Una búsqueda de FONDO va a tocar aMule (ya pasó la ventana manual).
        Para que la pestaña Descargas pueda avisar de que hay una automática en
        curso (ver background_active)."""
        with self._lock:
            self._bg += 1

    def exit_background(self) -> None:
        with self._lock:
            self._bg = max(0, self._bg - 1)

    def background_active(self) -> bool:
        """¿Hay alguna búsqueda automática tocando aMule en este momento?"""
        with self._lock:
            return self._bg > 0

    def note_manual_activity(self, seconds: float = MANUAL_GUARD_S) -> None:
        """La interfaz llama a esto al buscar / ver resultados / descargar a
        mano: refresca la ventana de prioridad."""
        with self._lock:
            self._until = max(self._until, time.monotonic() + seconds)

    def clear(self) -> None:
        with self._lock:
            self._until = 0.0

    def active(self) -> bool:
        with self._lock:
            return time.monotonic() < self._until

    def seconds_left(self) -> float:
        with self._lock:
            return max(0.0, self._until - time.monotonic())

    def wait_until_clear(self, max_wait: float = BG_MAX_WAIT_S,
                         cancel: "threading.Event | None" = None,
                         poll: float = 1.0) -> bool:
        """Para una búsqueda de FONDO: espera a que se cierre la ventana
        manual. Devuelve True si quedó libre (puede seguir) y False si se
        agotó *max_wait* o se canceló (debe seguir igualmente / posponer).

        El lock de aMule es aparte: esto solo decide CUÁNDO intentar cogerlo."""
        if not self.active():
            return True
        deadline = time.monotonic() + max(0.0, max_wait)
        while self.active():
            if cancel is not None and cancel.is_set():
                return False
            now = time.monotonic()
            if now >= deadline:
                return False
            left = min(poll, deadline - now)
            if cancel is not None:
                cancel.wait(max(0.0, left))
            else:
                time.sleep(max(0.0, left))
        return True
