"""
Pestaña "Historial" en Qt (dentro de Info): subidas, reasignaciones y
borrados (de este equipo o, con "Ver todo el servidor", de todos). Buscar,
reintentar una subida fallida, reasignar una subida (corregir y mover),
exportar el historial o el log, limpiar. Las solicitudes de la web viven en
su propia subpestaña (gui_qt/info/requests.py).

Datos y sincronización: core/app_history_core.py y app_files_core.py (vía host).
"""

from __future__ import annotations

import datetime
import json
import os
import re
import threading
import zipfile
from pathlib import Path

from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt, QTimer
from PySide6.QtGui import QAction, QBrush, QColor, QGuiApplication
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QFileDialog, QHBoxLayout,
                               QLabel, QLineEdit, QMessageBox, QMenu, QPushButton, QTableView, QVBoxLayout,
                               QWidget)

from core.download_requests import ACTIVE_STATUSES, LAUNCHABLE_STATUSES
from core.status_colors import ERROR_COLOR, PENDING_COLOR, SUCCESS_COLOR, WARNING_COLOR
from gui_qt import theme
from gui_qt.columns import fill_columns
from gui_qt.actions import Action, ActionsDelegate, ActionsRole
from gui_qt.dialogs import confirm

H_DATE, H_FILE, H_KIND, H_WHO, H_DEST, H_SIZE, H_STATE, H_ACT = range(8)
HEADERS = ["Fecha", "Archivo", "Tipo", "Cliente", "Destino FTP / motivo", "Tamaño", "Estado", ""]
#: Subidas que no se hicieron: en "Destino FTP / motivo" va el motivo.
NOT_UPLOADED = ("error", "omitido", "cancelado")
STATE_COLORS = {"ok": SUCCESS_COLOR, "error": ERROR_COLOR, "omitido": WARNING_COLOR,
                "cancelado": WARNING_COLOR}
REQ_COLORS = {"done": SUCCESS_COLOR, "failed": ERROR_COLOR, "downloading": WARNING_COLOR,
              "claimed": WARNING_COLOR}


def _size(sz) -> str:
    # Mismo formato que el resto de la app (antes no pasaba de MB:
    # "1434000.0 MB" en vez de 1,4 TB).
    from core.fmt import fmt_size
    try:
        return fmt_size(int(sz or 0))
    except (TypeError, ValueError):
        return fmt_size(0)


def upload_summary(rows: list, now: float | None = None) -> str:
    """Resumen de lo subido entre *rows* (registros de historial):
    "N subidas · X en total · hoy X · últimos 7 días X". "" si no hay."""
    import datetime as _dt
    import time as _t
    ts_now = now if now is not None else _t.time()
    today = _dt.datetime.fromtimestamp(ts_now).date()
    n = total = day = week = 0
    for e in rows or []:
        if not isinstance(e, dict) or e.get("kind", "subida") != "subida" or e.get("status", "ok") != "ok":
            continue
        try:
            size = int(e.get("size") or 0)
            ts = float(e.get("ts") or 0)
        except (TypeError, ValueError):
            continue
        n += 1
        total += size
        if ts:
            d = _dt.datetime.fromtimestamp(ts).date()
            if d == today:
                day += size
            if (today - d).days < 7:
                week += size
    if not n:
        return ""
    return (f"{n} subida{'s' if n != 1 else ''} correcta{'s' if n != 1 else ''} · {_size(total)} en total"
            f" · hoy {_size(day)} · últimos 7 días {_size(week)}")


class HistoryModel(QAbstractTableModel):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.rows: list = []

    def set_rows(self, rows):
        self.beginResetModel()
        self.rows = list(rows)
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
        e = self.rows[index.row()]
        col = index.column()
        kind = e.get("kind", "subida")
        st = e.get("status", "ok")
        is_req, is_del = kind == "solicitud", kind == "borrado"
        is_reassign = kind == "reasignacion"
        error_msg = e.get("error_msg", "")
        showing_error = st in NOT_UPLOADED and bool(error_msg) and not is_del and not is_req
        if role in (Qt.DisplayRole, Qt.ToolTipRole):
            if col == H_DATE:
                try:
                    return datetime.datetime.fromtimestamp(e.get("ts", 0)).strftime("%d/%m/%Y %H:%M")
                except Exception:
                    return "—"
            if col == H_FILE:
                return e.get("name", "") if (is_req or is_del) else e.get("filename", "")
            if col == H_KIND:
                return ("Solicitud" if is_req else "Borrado" if is_del
                        else "Reasignación" if is_reassign
                        else "Adelgazar" if e.get("slim") else "Subida")
            if col == H_WHO:
                return e.get("person", "")
            if col == H_DEST:
                if is_req:
                    return e.get("detail", "")
                if is_del:
                    return e.get("reason", "")
                if showing_error:
                    return error_msg
                # Registros de antes de corregirlo: "Temporada 05//x.mkv"
                dest = re.sub(r"/{2,}", "/", e.get("remote", "") or "")
                # Una reasignación enseña a dónde está ahora; el tooltip, de
                # dónde se movió.
                if is_reassign and role == Qt.ToolTipRole and e.get("old_remote"):
                    return f"Ahora: {dest}\nAntes: {e.get('old_remote')}"
                return dest
            if col == H_SIZE:
                return "—" if is_req else _size(e.get("size", 0))
            if col == H_STATE:
                return e.get("status_es", "") if is_req else st.capitalize()
        elif role == Qt.ForegroundRole:
            if col == H_STATE:
                c = REQ_COLORS.get(st, PENDING_COLOR) if is_req else \
                    STATE_COLORS.get(st, PENDING_COLOR)
                return QBrush(QColor(c))
            if col == H_DEST and showing_error:
                return QBrush(QColor(STATE_COLORS[st]))
            if col == H_DEST and is_req and st == "failed":
                return QBrush(QColor(ERROR_COLOR))
        elif role == ActionsRole and col == H_ACT:
            if is_req:
                can_cancel = st in ACTIVE_STATUSES
                can_launch = st in LAUNCHABLE_STATUSES
                return [Action("search", "🔍", theme.ICON_AMULE,
                               "Buscar a mano en Descargas lo pedido por esta solicitud."),
                        Action("download", "⬇", theme.ICON_DL_IDLE,
                               ("Volver a pedirla y descargarla ahora mismo (como solicitud nueva)."
                                if st == "cancelled" else
                                "Descargar ahora mismo (reclama y lanza la descarga automática).")
                               if can_launch else "Ya está en marcha o terminada.",
                               enabled=can_launch),
                        Action("cancel", "✕", theme.ICON_IGNORE,
                               "Cancelar esta solicitud (libera la cola y quita su descarga de aMule)."
                               if can_cancel else "Solo se puede cancelar una solicitud activa.",
                               enabled=can_cancel)]
            # Una subida correcta se puede "Reasignar" (corregir identificación
            # y mover en el servidor); una que no se hizo, "Reintentar". Nunca
            # las dos a la vez, así que la fila enseña una sola acción.
            has_remote = "/" in e.get("remote", "")
            if st == "ok" and not is_del and not is_req and has_remote:
                return [Action("reassign", "✏", theme.ICON_RESTORE,
                               "Corregir la identificación de esta subida y moverla en el servidor "
                               "a su carpeta y nombre correctos.")]
            can_retry = st in NOT_UPLOADED and not is_del and not is_req and has_remote
            return [Action("retry", "🔄", theme.ICON_DL_IDLE,
                           "Volver a intentar esta subida con el mismo archivo local." if can_retry else
                           "Solo se puede reintentar una subida que no se hizo (un borrado no).",
                           enabled=can_retry)]
        return None


class HistoryTab(QWidget):
    def __init__(self, host, parent=None):
        super().__init__(parent)
        self.host = host
        self.ctx = host.ctx
        self._all: list = []
        self._build_ui()
        host.history_view = self
        self.refresh()

    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 8)
        head = QHBoxLayout()
        self.title = QLabel("Historial")
        self.title.setStyleSheet("font-size: 13pt; font-weight: bold;")
        head.addWidget(self.title)
        self.show_all = QCheckBox("Ver todo el servidor")
        self.show_all.setToolTip("Subidas, reasignaciones y borrados de todos los equipos de este servidor")
        self.show_all.toggled.connect(self._on_show_all)
        head.addWidget(self.show_all)
        head.addStretch(1)
        self.search = QLineEdit()
        self.search.setPlaceholderText("Buscar archivo, destino, cliente...")
        self.search.setClearButtonEnabled(True)
        self.search.setFixedWidth(260)
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(200)
        self._search_timer.timeout.connect(self._apply_search)
        self.search.textChanged.connect(lambda _t: self._search_timer.start())
        head.addWidget(self.search)
        for text, fn in (("🗑 Limpiar historial", self._clear), ("📥 Descargar log completo", self._export_log),
                         ("📥 Descargar historial", self._export_history)):
            b = QPushButton(text)
            b.clicked.connect(fn)
            head.addWidget(b)
        root.addLayout(head)

        self.model = HistoryModel(self)
        self.view = QTableView()
        self.view.setModel(self.model)
        self.view.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.view.setAlternatingRowColors(True)
        self.view.setShowGrid(False)
        self.view.setWordWrap(False)
        self.view.verticalHeader().hide()
        self.view.verticalHeader().setDefaultSectionSize(24)
        self.view.setMouseTracking(True)
        self.delegate = ActionsDelegate(self.view)
        self.delegate.actionTriggered.connect(self._on_action)
        self.view.setItemDelegateForColumn(H_ACT, self.delegate)
        self.view.setContextMenuPolicy(Qt.CustomContextMenu)
        self.view.customContextMenuRequested.connect(self._context_menu)
        hdr = self.view.horizontalHeader()
        fill_columns(self.view, H_FILE, H_DEST, key="history")
        for c, w in ((H_DATE, 125), (H_KIND, 75), (H_WHO, 110), (H_SIZE, 75), (H_STATE, 90), (H_ACT, 40)):
            hdr.resizeSection(c, w)
        root.addWidget(self.view, 1)
        self.empty = QLabel("")
        self.empty.setStyleSheet(f"color: {PENDING_COLOR};")
        root.addWidget(self.empty)

    # ── Datos ──

    def refresh(self):
        host = self.host
        if self.show_all.isChecked():
            self._all = list(reversed(host._shared_activity_history))
            self.title.setText(f"Historial  ({len(self._all)} registros, todo el servidor)")
        else:
            history = host._load_history_combined()
            self._all = list(reversed(history))
            self.title.setText(f"Historial  ({len(history)} registros)")
        host._history_all = self._all
        self._apply_search()

    def _apply_search(self):
        q = self.search.text().strip().lower()
        rows = [e for e in self._all if self.host._history_entry_matches(e, q)] if q else self._all
        self.model.set_rows(rows)
        if rows:
            summary = upload_summary(rows)
            self.empty.setText((("Búsqueda: " if q else "") + summary) if summary else "")
        elif q:
            self.empty.setText("Ningún registro coincide con la búsqueda.")
        else:
            self.empty.setText("Sin registros todavía.")

    def on_activity_synced(self):
        if self.host._history_visible and self.show_all.isChecked():
            self.refresh()

    def on_shown(self):
        self.host._history_visible = True
        self.host._sync_activity_history_from_ftp()
        self.refresh()

    def on_hidden(self):
        self.host._history_visible = False

    def _on_show_all(self, on: bool):
        self.refresh()

    # ── Acciones ──

    def _row_name(self, e: dict) -> str:
        kind = e.get("kind", "subida")
        return e.get("name", "") if kind in ("solicitud", "borrado") else e.get("filename", "")

    def _copy(self, text: str):
        QGuiApplication.clipboard().setText(text)
        self.ctx.set_status(f"Copiado: {text[:80]}", SUCCESS_COLOR)

    def _context_menu(self, pos):
        index = self.view.indexAt(pos)
        if not index.isValid() or not (0 <= index.row() < len(self.model.rows)):
            return
        self.view.selectRow(index.row())
        row, e = index.row(), self.model.rows[index.row()]
        kind = e.get("kind", "subida")
        st = e.get("status", "ok")
        menu = QMenu(self.view)

        def add(text, fn, enabled=True):
            a = QAction(text, menu)
            a.setEnabled(enabled)
            a.triggered.connect(lambda _c=False, f=fn: f())
            menu.addAction(a)

        if kind != "solicitud":
            can_retry = st in NOT_UPLOADED and kind != "borrado" and "/" in e.get("remote", "")
            add("🔄 Reintentar subida", lambda: self._on_action(
                self.model.index(row, 0), "retry"), can_retry)
            add("✏ Reasignar (corregir y mover)…", lambda: self._reassign(e),
                self._can_reassign(e))
            menu.addSeparator()
        add("📋 Copiar nombre", lambda: self._copy(self._row_name(e)),
            bool(self._row_name(e)))
        menu.exec(self.view.viewport().mapToGlobal(pos))

    def _on_action(self, index: QModelIndex, action_id: str):
        if not (0 <= index.row() < len(self.model.rows)):
            return
        e = self.model.rows[index.row()]
        if action_id == "reassign":
            self._reassign(e)
            return
        if action_id != "retry":
            return
        local_path = e.get("local_path", "")
        if not local_path or not os.path.exists(local_path):
            QMessageBox.warning(self, "No se puede reintentar",
                                "El archivo original ya no está en esa ubicación -- súbelo de nuevo desde Archivos.")
            return
        remote = e.get("remote", "")
        if not remote or "/" not in remote:
            QMessageBox.warning(self, "No se puede reintentar", "Falta la ruta de destino de este registro.")
            return
        remote_dir, remote_filename = remote.rsplit("/", 1)
        self.ctx.set_status(f"Reintentando: {Path(local_path).name}")
        threading.Thread(target=self.host._retry_history_upload_worker,
                         args=(local_path, remote_dir + "/", remote_filename), daemon=True).start()

    def _can_reassign(self, e: dict) -> bool:
        return (e.get("kind", "subida") == "subida" and e.get("status") == "ok"
                and "/" in (e.get("remote") or ""))

    def _reassign(self, e: dict):
        """Lleva esta subida a la pestaña Archivos para corregir su
        identificación y moverla en el servidor (ver
        MainWindow.reassign_in_files_from_history)."""
        if not self._can_reassign(e):
            QMessageBox.warning(self, "No se puede reasignar",
                                "Solo se puede reasignar una subida correcta que conste en el servidor.")
            return
        win = getattr(self.host, "window", None)
        if win is None or not hasattr(win, "reassign_in_files_from_history"):
            return
        win.reassign_in_files_from_history(e)

    def _clear(self):
        if not confirm(self, "Limpiar historial",
                       "¿Borrar el historial de subidas, reasignaciones y borrados de este equipo?",
                       "Solo se borra el registro local; los archivos del servidor no se tocan.",
                       confirm_text="Limpiar", danger=True):
            return
        for path_fn in (self.host._history_path, self.host._deletion_history_path):
            try:
                path_fn().write_text("[]", encoding="utf-8")
            except Exception:
                pass
        self.refresh()
        self.ctx.set_status("Historial borrado", WARNING_COLOR)

    def _export_history(self):
        dest, _f = QFileDialog.getSaveFileName(self, "Descargar historial", "historial.json",
                                               "JSON (*.json);;Todos los archivos (*.*)")
        if not dest:
            return
        try:
            Path(dest).write_text(json.dumps(self.host._load_history_combined(), ensure_ascii=False, indent=2),
                                  encoding="utf-8")
            self.ctx.set_status(f"Historial guardado en {dest}", SUCCESS_COLOR)
        except Exception as e:
            self.ctx.set_status(f"No se pudo guardar el historial: {e}", ERROR_COLOR)

    def _export_log(self):
        dest, _f = QFileDialog.getSaveFileName(self, "Descargar log completo", "logs_aibechos.zip",
                                               "Archivo ZIP (*.zip);;Todos los archivos (*.*)")
        if not dest:
            return
        from core.appdirs import app_data_dir
        from core.log_export import collect_log_files
        found = 0
        try:
            with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as zf:
                for p in collect_log_files(app_data_dir()):
                    zf.write(p, arcname=p.name)
                    found += 1
            self.ctx.set_status(f"{found} archivo(s) de log guardados en {dest}" if found else
                                "No se encontró ningún archivo de log todavía",
                                SUCCESS_COLOR if found else WARNING_COLOR)
        except Exception as e:
            self.ctx.set_status(f"No se pudo guardar el log: {e}", ERROR_COLOR)
