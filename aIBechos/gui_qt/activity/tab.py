"""Pestaña "Actividad": ¿qué está haciendo la app ahora mismo?

Vista de alto nivel, de solo lectura, que reúne las subidas en curso y el estado
del autocompletado (⚡) de cada serie -- descargando, atascado probando una
alternativa, o esperando el próximo reintento con su cuenta atrás. La cola cruda
de aMule (hashes, cancelar, alternativas) vive en la pestaña Descargas; esto es
la foto de conjunto por serie/episodio.

La lógica está en core/activity_center.py (puro) + core/app_activity.py (mixin);
aquí solo se pinta y se sondea cada pocos segundos, leyendo la cola de aMule en
segundo plano solo si hay descargas del ⚡ que enriquecer.
"""

from __future__ import annotations

from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt, QTimer
from PySide6.QtGui import QBrush, QColor
from PySide6.QtWidgets import (QAbstractItemView, QHBoxLayout, QLabel,
                               QPushButton, QTableView, QVBoxLayout, QWidget)

from core import activity_center
from core.status_colors import PENDING_COLOR, SUCCESS_COLOR, WARNING_COLOR
from gui_qt.bridge import run_in_thread, ui
from gui_qt.columns import fill_columns
from gui_qt.files.model import ProgressDelegate, ProgressRole

POLL_MS = 3000

C_WHAT, C_PHASE, C_PROG, C_DETAIL = range(4)
HEADERS = ["Qué", "Estado", "Progreso", "Detalle"]

_PHASE_COLOR = {
    activity_center.UPLOAD: SUCCESS_COLOR,
    activity_center.DOWNLOAD: SUCCESS_COLOR,
    activity_center.STUCK: WARNING_COLOR,
    activity_center.BLOCKED: WARNING_COLOR,
    activity_center.RETRY: PENDING_COLOR,
    activity_center.REQUEST: PENDING_COLOR,
    activity_center.SYSTEM: PENDING_COLOR,
}


class ActivityModel(QAbstractTableModel):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.rows: list = []

    def set_rows(self, rows):
        # Sin parpadeo: si las mismas filas siguen (misma lista de etiquetas en
        # el mismo orden), solo se actualizan las celdas que cambian (fase, %,
        # cuenta atrás) con dataChanged, en vez de resetear toda la tabla cada
        # 3 s -- mismo truco que la cola de Descargas (ActiveModel.set_rows).
        rows = list(rows or [])
        if rows and [r.get("label") for r in rows] == [r.get("label") for r in self.rows]:
            self.rows = rows
            self.dataChanged.emit(self.index(0, 0),
                                  self.index(len(rows) - 1, len(HEADERS) - 1))
            return
        self.beginResetModel()
        self.rows = rows
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent=QModelIndex()):
        return len(HEADERS)

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        if orientation == Qt.Horizontal and role == Qt.DisplayRole:
            return HEADERS[section]
        return None

    def flags(self, index):
        return Qt.ItemIsEnabled | Qt.ItemIsSelectable if index.isValid() else Qt.NoItemFlags

    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid() or index.row() >= len(self.rows):
            return None
        r = self.rows[index.row()]
        col = index.column()
        if role == Qt.DisplayRole:
            if col == C_WHAT:
                return f"{r.get('icon', '•')}  {r.get('label', '')}"
            if col == C_PHASE:
                return r.get("phase", "")
            if col == C_DETAIL:
                return r.get("detail", "")
            if col == C_PROG:
                return None
        elif role == Qt.ForegroundRole and col == C_PHASE:
            return QBrush(QColor(_PHASE_COLOR.get(r.get("kind"), PENDING_COLOR)))
        elif role == ProgressRole and col == C_PROG:
            return r.get("progress")
        elif role == Qt.ToolTipRole and col == C_WHAT:
            return r.get("label", "")
        return None


class ActivityTab(QWidget):
    def __init__(self, host, parent=None):
        super().__init__(parent)
        self.host = host
        self._visible = False
        self._build_ui()
        self._poll = QTimer(self)
        self._poll.setInterval(POLL_MS)
        self._poll.timeout.connect(self._refresh)

    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 8)
        head = QHBoxLayout()
        title = QLabel("Actividad")
        title.setStyleSheet("font-weight: bold; font-size: 12pt;")
        head.addWidget(title)
        self.summary_lbl = QLabel("")
        self.summary_lbl.setStyleSheet(f"color: {PENDING_COLOR};")
        head.addWidget(self.summary_lbl, 1)
        refresh = QPushButton("↻ Actualizar")
        refresh.clicked.connect(self._refresh)
        head.addWidget(refresh)
        root.addLayout(head)

        hint = QLabel("Subidas en curso y lo que el autocompletado (⚡) está haciendo con cada serie. "
                      "La cola detallada de aMule está en la pestaña Descargas.")
        hint.setWordWrap(True)
        hint.setStyleSheet(f"color: {PENDING_COLOR}; font-size: 9pt;")
        root.addWidget(hint)

        self.empty_lbl = QLabel("No hay nada en curso ahora mismo.\n\nCuando haya subidas o el "
                                "autocompletado esté bajando capítulos, aparecerán aquí.")
        self.empty_lbl.setAlignment(Qt.AlignCenter)
        self.empty_lbl.setStyleSheet(f"color: {PENDING_COLOR};")
        root.addWidget(self.empty_lbl)

        self.model = ActivityModel(self)
        self.view = QTableView()
        self.view.setModel(self.model)
        self.view.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.view.setSelectionMode(QAbstractItemView.NoSelection)
        self.view.setAlternatingRowColors(True)
        self.view.setShowGrid(False)
        self.view.setWordWrap(False)
        self.view.verticalHeader().hide()
        self.view.verticalHeader().setDefaultSectionSize(28)
        self.view.setItemDelegateForColumn(C_PROG, ProgressDelegate(self.view))
        fill_columns(self.view, C_WHAT, key="activity")
        hdr = self.view.horizontalHeader()
        for c, w in ((C_PHASE, 220), (C_PROG, 120), (C_DETAIL, 220)):
            hdr.resizeSection(c, w)
        root.addWidget(self.view, 1)

    # ── Visibilidad: solo se sondea con la pestaña a la vista ──

    def on_shown(self):
        self._visible = True
        self._refresh()
        self._poll.start()

    def on_hidden(self):
        self._visible = False
        self._poll.stop()

    def _refresh(self):
        # Si hay descargas del ⚡ que enriquecer con %, se lee la cola de aMule
        # en segundo plano y se pinta UNA vez con los datos buenos: pintar antes
        # el intermedio "(sin datos)" haría parpadear el % cada 3 s. Solo se
        # pinta el intermedio la primera vez (tabla aún vacía), para dar algo al
        # instante. Sin descargas, el snapshot es barato (sin red) y se pinta ya.
        if self._visible and self.host._activity_has_downloads():
            if not self.model.rows:
                rows, summary = self.host._activity_snapshot(None)
                self._render(rows, summary)
            self._refresh_with_amule()
            return
        rows, summary = self.host._activity_snapshot(None)
        self._render(rows, summary)

    def _refresh_with_amule(self):
        host = self.host

        def worker():
            queue = None
            try:
                with host._amule_ec_lock:
                    ec = host._downloads_open_ec()
                    if ec is not None:
                        try:
                            queue = {it["hash_hex"]: it for it in (ec.get_download_queue() or [])
                                     if it.get("hash_hex")}
                        finally:
                            try:
                                ec.close()
                            except Exception:
                                pass
            except Exception:
                queue = None
            if queue is None:
                return
            rows, summary = host._activity_snapshot(queue)
            ui(lambda: self._render(rows, summary) if self._visible else None)
        run_in_thread(worker)

    def _render(self, rows, summary):
        self.model.set_rows(rows)
        self.summary_lbl.setText(summary)
        has = bool(rows)
        self.view.setVisible(has)
        self.empty_lbl.setVisible(not has)
