"""
Diálogos de la pestaña Archivos en Qt -- mismos textos, botones y valores de
resultado que los CTkToplevel de gui/app.py, porque la lógica compartida
(core/app_files_core.py) decide según ese .result:

  OverwriteDialog       "overwrite" | "skip" | "all" | "skip_all" | "replace" | "replace_all"
  StaleUploadDialog     "delete_upload" | "no_delete" | "delete_upload_all" | "no_delete_all" | None
  SeriesMatchDialog     "yes" | "no" | None
  BatchConflictDialog   "replace" | "keep" | "skip" | "one_by_one"  (X = "skip")
  RemoveEntryDialog     una opción de core.remote_presence | None
  ConfirmRemovalDialog  True | False
  RemoveEntriesDialog   una opción de core.remote_presence (botón Eliminar) | None
  ConfirmBulkRemovalDialog True | False
  ClearDialog           "solo_subidos" | "todo" | None

Los .ask(...) se llaman en el hilo de la interfaz y devuelven el diálogo ya
cerrado (con .result), igual que construir el CTkToplevel en Tk.
"""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QCheckBox, QDialog, QHBoxLayout, QLabel, QLineEdit, QPushButton,
                               QScrollArea, QVBoxLayout)

from core import remote_presence as rp
from gui_qt import theme


class _ChoiceDialog(QDialog):
    """Diálogo modal de texto + fila(s) de botones; cada botón cierra con su
    resultado. Cerrar con la X devuelve *close_result*."""

    def __init__(self, parent, title: str, close_result=None, width: int = 440):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setModal(True)
        self.setMinimumWidth(width)
        self.result = close_result
        self._close_result = close_result
        self._lay = QVBoxLayout(self)
        self._lay.setContentsMargins(22, 18, 22, 18)
        self._lay.setSpacing(8)

    def label(self, text: str, bold=False, size=None, color=None, selectable=False):
        lbl = QLabel(text)
        lbl.setWordWrap(True)
        css = []
        if bold:
            css.append("font-weight: bold;")
        if size:
            css.append(f"font-size: {size}pt;")
        if color:
            css.append(f"color: {color};")
        lbl.setStyleSheet(" ".join(css))
        if selectable:
            lbl.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self._lay.addWidget(lbl)
        return lbl

    def buttons(self, specs: list):
        """specs: [(texto, resultado, estilo)] -- estilo: "accent"/"danger"/None."""
        row = QHBoxLayout()
        row.addStretch(1)
        for text, result, style in specs:
            b = QPushButton(text)
            if style == "accent":
                b.setProperty("accent", True)
            elif style == "danger":
                b.setProperty("danger", True)
            b.clicked.connect(lambda _=False, r=result: self._close(r))
            row.addWidget(b)
        row.addStretch(1)
        self._lay.addLayout(row)

    def _close(self, result):
        self.result = result
        self.accept()

    def reject(self):
        self.result = self._close_result
        super().reject()

    @classmethod
    def ask(cls, parent, *args, **kwargs):
        dlg = cls(parent, *args, **kwargs)
        dlg.exec()
        return dlg


class OverwriteDialog(_ChoiceDialog):
    def __init__(self, parent, filename: str, title="Archivo ya existe",
                 message="El archivo ya existe en el servidor:", overwrite_label="Sobrescribir",
                 all_label="Sobrescribir todos", skip_all_label="Omitir todos", close_result="skip",
                 show_all_button=True, show_skip_all_button=False,
                 replace_label=None, replace_all_label=None, note=None):
        super().__init__(parent, title, close_result=close_result, width=420)
        self.label(message, size=11)
        self.label(filename, color=theme.PENDING_COLOR, selectable=True)
        if note:
            self.label(note, color=theme.PENDING_COLOR)
        # *replace_label*: botón "Sustituir" (subir y, si sale bien, borrar
        # el archivo mostrado) -- solo el diálogo de duplicado lo usa.
        specs = []
        if replace_label:
            specs.append((replace_label, "replace", "accent"))
        specs += [(overwrite_label, "overwrite", None if replace_label else "accent"),
                  ("Omitir", "skip", None)]
        if show_all_button:
            specs.append((all_label, "all", "danger"))
        if show_skip_all_button:
            specs.append((skip_all_label, "skip_all", None))
        self.buttons(specs)
        if show_all_button and replace_all_label:
            self.buttons([(replace_all_label, "replace_all", "danger")])


class StaleUploadDialog(_ChoiceDialog):
    def __init__(self, parent, desired: str, stale: str, show_all_buttons: bool = True):
        super().__init__(parent, "Resto de una subida anterior", close_result=None, width=500)
        self.label("Este archivo ya se subió con otro nombre (identificación anterior).", bold=True)
        self.label(f"Resto en el servidor:\n{stale}\n\nSe va a subir ahora como:\n{desired}",
                   color=theme.PENDING_COLOR, selectable=True)
        self.label("El viejo puede haber quedado a medio subir. ¿Borrarlo del servidor?",
                   color=theme.PENDING_COLOR)
        self.buttons([("Borrar resto y subir", "delete_upload", "danger"),
                      ("No borrar, subir", "no_delete", "accent")])
        if show_all_buttons:
            self.buttons([("Borrar resto y subir (todos)", "delete_upload_all", "danger"),
                          ("No borrar, subir (todos)", "no_delete_all", "accent")])
        self.buttons([("Cancelar la subida", None, None)])


class BatchConflictDialog(_ChoiceDialog):
    """Una sola pregunta para todos los conflictos de una tanda de subida
    (ver FilesUploadMixin._prescan_batch_conflicts). *items*:
    [(nombre, [motivo, ...])]."""

    def __init__(self, parent, items: list, total: int, show_keep: bool = True):
        super().__init__(parent, "Archivos que ya están en el servidor", close_result="skip", width=560)
        n = len(items)
        self.label(f"{n} de {total} archivo{'s' if total != 1 else ''} de esta subida "
                   f"{'chocan' if n != 1 else 'choca'} con lo que ya hay en el servidor:",
                   bold=True, size=11)
        text = "\n".join(f"• {name}\n      {'; '.join(reasons)}" for name, reasons in items)
        lbl = QLabel(text)
        lbl.setWordWrap(True)
        lbl.setTextInteractionFlags(Qt.TextSelectableByMouse)
        lbl.setStyleSheet(f"color: {theme.PENDING_COLOR};")
        area = QScrollArea()
        area.setWidgetResizable(True)
        area.setWidget(lbl)
        area.setMinimumHeight(min(320, 46 * n + 10))
        self._lay.addWidget(area)
        self.label("Sustituir: los que ya están completos se sobrescriben, las otras versiones "
                   "se borran SOLO si la subida nueva termina bien y los restos antiguos se borran."
                   + ("\nSubir sin borrar nada: se suben conservando lo que hay; los que ya están "
                      "completos con el mismo nombre se omiten." if show_keep else ""),
                   color=theme.PENDING_COLOR, size=9)
        specs = [("Sustituir todo", "replace", "danger")]
        if show_keep:
            specs.append(("Subir sin borrar nada", "keep", "accent"))
        specs.append(("Omitir estos", "skip", None))
        self.buttons(specs)
        self.buttons([("Preguntar uno a uno", "one_by_one", None)])


class SeriesMatchDialog(_ChoiceDialog):
    def __init__(self, parent, desired: str, existing: str):
        super().__init__(parent, "¿Es la misma serie?", close_result=None)
        self.label("Ya existe una carpeta con un nombre parecido en el FTP.", bold=True)
        self.label(f"Serie a subir:\n{desired}\n\nCarpeta existente:\n{existing}",
                   color=theme.PENDING_COLOR, selectable=True)
        self.label("¿Es la misma serie? Si respondes que sí, se subirá dentro de esa carpeta.",
                   color=theme.PENDING_COLOR)
        self.buttons([("Sí, usar esa carpeta", "yes", "accent"),
                      ("No, crear carpeta nueva", "no", None)])


class RemoveEntryDialog(_ChoiceDialog):
    _TEXTOS = {
        rp.QUITAR_LISTA: ("Quitar solo de la lista",
                          "El archivo se queda donde está. Solo desaparece de aquí.", None),
        rp.QUITAR_Y_LOCAL: ("Quitar y borrar en local",
                            "Además se borra el archivo de tu disco.", "danger"),
        rp.QUITAR_LOCAL_Y_REMOTO: ("Quitar y borrar en local y en el servidor",
                                   "Además se borra de tu disco Y del servidor.", "danger"),
    }

    def __init__(self, parent, name: str, opciones: list, local_path: str, remote_path: str):
        super().__init__(parent, "Quitar archivo", close_result=None, width=480)
        self.label("¿Qué quieres hacer con este archivo?", bold=True, size=11)
        self.label(name, bold=True, selectable=True)
        for opt in opciones:
            etiqueta, detalle, style = self._TEXTOS[opt]
            b = QPushButton(etiqueta)
            if style:
                b.setProperty(style, True)
            b.clicked.connect(lambda _=False, o=opt: self._close(o))
            self._lay.addWidget(b)
            self.label(detalle, color=theme.PENDING_COLOR, size=9)
        faltan = []
        if rp.QUITAR_Y_LOCAL not in opciones:
            faltan.append("El archivo ya no está en tu disco.")
        elif rp.QUITAR_LOCAL_Y_REMOTO not in opciones:
            faltan.append("No consta subido al servidor (o no se sabe dónde quedó).")
        if faltan:
            self.label(" ".join(faltan), color="#7f8c8d", size=9)
        self.buttons([("Cancelar", None, None)])


class ConfirmRemovalDialog(_ChoiceDialog):
    def __init__(self, parent, name: str, local_path: str, remote_path: str):
        super().__init__(parent, "Confirmar borrado", close_result=False, width=480)
        self.label("Se va a borrar de verdad", bold=True, size=11)
        self.label(name, bold=True, selectable=True)
        if local_path:
            self.label("En tu disco:", color=theme.PENDING_COLOR, size=9)
            self.label(local_path, selectable=True)
        if remote_path:
            self.label("En el servidor:", color=theme.PENDING_COLOR, size=9)
            self.label(remote_path, selectable=True)
        self.label("Esta acción NO se puede deshacer.", bold=True, color=theme.ERROR_COLOR)
        self.buttons([("Cancelar", False, None), ("Sí, borrar", True, "danger")])


def _plural(n: int, uno: str, varios: str) -> str:
    return f"{n} {uno if n == 1 else varios}"


class RemoveEntriesDialog(_ChoiceDialog):
    """Botón "Eliminar": opciones según dónde están los archivos. Todas
    los quitan de la lista."""

    def __init__(self, parent, names: list, counts: dict, opciones: list):
        super().__init__(parent, "Eliminar", close_result=None, width=480)
        n = counts["total"]
        self.label(f"¿Qué quieres hacer con {'este archivo' if n == 1 else f'estos {n} archivos'}?",
                   bold=True, size=11)
        if n == 1:
            self.label(names[0], bold=True, selectable=True)
        else:
            lbl = QLabel("\n".join(f"• {x}" for x in names))
            lbl.setTextInteractionFlags(Qt.TextSelectableByMouse)
            area = QScrollArea()
            area.setWidgetResizable(True)
            area.setWidget(lbl)
            area.setMinimumHeight(min(200, 20 * n + 10))
            self._lay.addWidget(area)

        donde = []
        if n == 1:
            if counts["both"]:
                donde.append("Está en tu disco y en el servidor.")
            elif counts["local"]:
                donde.append("Está solo en tu disco (no consta subido al servidor).")
            elif counts["remote"]:
                donde.append("Está solo en el servidor (ya no está en tu disco).")
            else:
                donde.append("No está ni en tu disco ni consta en el servidor.")
        else:
            donde.append(f"En tu disco: {counts['local']}  ·  En el servidor: {counts['remote']}"
                         f"  ·  En los dos: {counts['both']}")
            if counts["none"]:
                donde.append(f"{_plural(counts['none'], 'no está', 'no están')} en ningún sitio.")
        self.label(" ".join(donde), color="#7f8c8d", size=9)

        textos = {
            rp.QUITAR_LISTA: ("Quitar solo de la lista",
                              "No se borra nada: los archivos se quedan donde están.", None),
            rp.BORRAR_LOCAL: (f"Borrar del disco ({counts['local']})",
                              "Se borran de tu disco. Lo que haya en el servidor se queda.", "danger"),
            rp.BORRAR_SERVIDOR: (f"Borrar del servidor ({counts['remote']})",
                                 "Se borran del servidor. Lo que haya en tu disco se queda.", "danger"),
            rp.BORRAR_AMBOS: ("Borrar del disco y del servidor",
                              "Se borran de los dos sitios, donde estén.", "danger"),
        }
        for opt in opciones:
            etiqueta, detalle, style = textos[opt]
            b = QPushButton(etiqueta)
            if style:
                b.setProperty(style, True)
            b.clicked.connect(lambda _=False, o=opt: self._close(o))
            self._lay.addWidget(b)
            self.label(detalle, color=theme.PENDING_COLOR, size=9)
        self.label("Cualquier opción quita los archivos de la lista.", color="#7f8c8d", size=9)
        self.buttons([("Cancelar", None, None)])


class ConfirmBulkRemovalDialog(_ChoiceDialog):
    def __init__(self, parent, local_paths: list, remote_paths: list):
        super().__init__(parent, "Confirmar borrado", close_result=False, width=520)
        partes = []
        if local_paths:
            partes.append(f"{_plural(len(local_paths), 'archivo', 'archivos')} de tu disco")
        if remote_paths:
            partes.append(f"{_plural(len(remote_paths), 'archivo', 'archivos')} del servidor")
        self.label("Se va a borrar de verdad: " + " y ".join(partes), bold=True, size=11)
        lineas = []
        if local_paths:
            lineas.append("En tu disco:")
            lineas += [f"   {p}" for p in local_paths]
        if remote_paths:
            if lineas:
                lineas.append("")
            lineas.append("En el servidor:")
            lineas += [f"   {p}" for p in remote_paths]
        lbl = QLabel("\n".join(lineas))
        lbl.setTextInteractionFlags(Qt.TextSelectableByMouse)
        area = QScrollArea()
        area.setWidgetResizable(True)
        area.setWidget(lbl)
        area.setMinimumHeight(min(260, 20 * len(lineas) + 10))
        self._lay.addWidget(area)
        self.label("Esta acción NO se puede deshacer.", bold=True, color=theme.ERROR_COLOR)
        self.buttons([("Cancelar", False, None), ("Sí, borrar", True, "danger")])


class ClearDialog(_ChoiceDialog):
    def __init__(self, parent, pendientes: int, cancel_label: str = "Limpiar todo y cancelar"):
        super().__init__(parent, "Limpiar lista", close_result=None, width=420)
        plural = "s" if pendientes != 1 else ""
        self.label("Hay una subida FTP en progreso.", bold=True)
        self.label(f"Aún queda{'n' if pendientes != 1 else ''} {pendientes} archivo{plural} por subir. "
                   "¿Qué quieres hacer?", color=theme.PENDING_COLOR)
        self.buttons([("Limpiar solo subidos", "solo_subidos", None),
                      (cancel_label, "todo", "danger")])


class DiscardErrorsDialog(_ChoiceDialog):
    """Limpiar cuando NO hay una tanda activa pero sí archivos en "error"
    (subida fallida): avisa antes de quitarlos. Son trabajo sin terminar que
    el usuario suele querer reintentar -- quitarlos en silencio hacía perder
    su estado sin preguntar. Devuelve "todo" para seguir, None para cancelar."""

    def __init__(self, parent, errores: int):
        super().__init__(parent, "Quitar archivos con error", close_result=None, width=440)
        plural = "s" if errores != 1 else ""
        self.label(f"Hay {errores} archivo{plural} con error de subida en la lista.", bold=True)
        self.label("Si limpias ahora se quitan de la lista (siguen en tu disco, pero "
                   "pierdes su estado y no podrás reintentar la subida desde aquí).",
                   color=theme.PENDING_COLOR)
        self.buttons([("Cancelar", None, None),
                      ("Quitar de todas formas", "todo", "danger")])


class SameSeriesDialog(_ChoiceDialog):
    """+ Carpeta con 2+ libros/cómics: ¿misma serie? (cerrar = uno a uno)."""

    def __init__(self, parent, n: int):
        super().__init__(parent, "¿Misma serie o colección?", close_result=False)
        self.label(f"Se han detectado {n} archivos de libro/cómic en esta carpeta.\n"
                   "¿Pertenecen todos a la misma serie o colección?", bold=True)
        self.buttons([("Sí, son la misma serie", True, "accent"),
                      ("No, identificar cada uno", False, None)])


class FixIdentificationDialog(QDialog):
    """"Corregir identificación": las dos maneras de arreglar un archivo
    mal identificado, en un solo sitio.

    - Arriba, lo DETECTADO del nombre (título/temporada/episodio, escribe
      en entry.detected): lo que se busca en TMDB. Al guardar, quien lo
      abre vuelve a identificar (self.mode == "search").
    - Abajo, "Usar este nombre exacto": nombre final escrito a mano, sin
      plantilla ni búsqueda, para lo que TMDB no tiene (real: "Vengadores
      Endgame Encore", que TMDB da siempre por Endgame 2019). Ver
      core/file_entry.py::apply_manual_name (self.mode == "manual").
    """

    def __init__(self, parent, entry, manual: bool | None = None):
        super().__init__(parent)
        from pathlib import Path as _Path
        self.setWindowTitle("Corregir identificación")
        self.entry = entry
        self.mode = "search"
        det = entry.detected or {}
        # Semilla de los campos: si el archivo YA está identificado, se parte
        # de lo identificado de verdad (media_info: título limpio de TMDB,
        # temporada y episodio), no de la detección cruda del nombre -- así,
        # si solo el número está mal, el resto ya viene puesto y no hay que
        # reescribirlo. Sin identificar, se cae a lo detectado del nombre.
        info = entry.media_info
        gi = (lambda a: getattr(info, a, None)) if info is not None else (lambda a: None)
        seed_title = gi("title") or det.get("title", "") or ""
        seed_season = gi("season") if gi("season") is not None else det.get("season")
        seed_episode = gi("episode") if gi("episode") is not None else det.get("episode")
        lay = QVBoxLayout(self)
        t = QLabel(entry.name)
        t.setStyleSheet("font-weight: bold;")
        t.setWordWrap(True)
        lay.addWidget(t)

        self._search_widgets = []

        def field(label, text):
            lbl = QLabel(label)
            edit = QLineEdit(text)
            lay.addWidget(lbl)
            lay.addWidget(edit)
            self._search_widgets += [lbl, edit]
            return edit

        head = QLabel("Qué buscar en TMDB")
        head.setStyleSheet("font-weight: bold;")
        lay.addWidget(head)
        self._search_widgets.append(head)
        self.title = field("Título", seed_title)
        self.title.setMinimumWidth(400)
        self.season = None
        if not entry.is_book:
            self.season = field("Temporada", "" if seed_season is None else str(seed_season))
        self.episode = field("Capítulo" if entry.is_comic else "Episodio",
                             "" if seed_episode is None else str(seed_episode))

        busy = entry.status in ("subiendo", "en_cola", "subido")
        self.use_manual = QCheckBox("Usar este nombre exacto (sin plantilla ni búsqueda)")
        lay.addSpacing(8)
        lay.addWidget(self.use_manual)
        row_name = QHBoxLayout()
        current = _Path(entry.new_name).stem if entry.new_name else det.get("title", "")
        self.name = QLineEdit(current or "")
        self.name.setPlaceholderText("p. ej. Vengadores Endgame Encore (2026)")
        row_name.addWidget(self.name, 1)
        row_name.addWidget(QLabel(entry.ext or ""))
        lay.addLayout(row_name)
        if busy:
            hint = "No se puede cambiar el nombre de algo que ya se está subiendo o ya está subido."
        elif entry.media_info:
            info = entry.media_info
            hint = (f"Para lo que TMDB no tiene. La carpeta sigue saliendo de la ficha "
                    f"«{info.title}{f' ({info.year})' if info.year else ''}», y no se toma por "
                    "duplicado de ella: solo choca un archivo con este mismo nombre.")
        else:
            hint = ("Para lo que TMDB no tiene. Sin ficha se sube como película, con el "
                    "título y el año que pongas en el nombre.")
        self.hint = QLabel(hint)
        self.hint.setWordWrap(True)
        self.hint.setStyleSheet(f"color: {theme.PENDING_COLOR};")
        lay.addWidget(self.hint)
        self.error = QLabel("")
        self.error.setStyleSheet(f"color: {theme.ERROR_COLOR};")
        self.error.setWordWrap(True)
        lay.addWidget(self.error)

        row = QHBoxLayout()
        self.save_btn = QPushButton()
        self.save_btn.setProperty("accent", True)
        self.save_btn.clicked.connect(self._save)
        cancel = QPushButton("Cancelar")
        cancel.clicked.connect(self.reject)
        row.addStretch(1)
        row.addWidget(self.save_btn)
        row.addWidget(cancel)
        lay.addLayout(row)

        self.use_manual.setEnabled(not busy)
        start_manual = entry.has_manual_name if manual is None else manual
        self.use_manual.setChecked(bool(start_manual) and not busy)
        self.use_manual.toggled.connect(self._sync)
        self._sync()
        (self.name if self.use_manual.isChecked() else self.title).setFocus()

    def _sync(self, *_):
        manual = self.use_manual.isChecked()
        self.name.setEnabled(manual)
        for w in self._search_widgets:
            w.setEnabled(not manual)
        self.save_btn.setText("Guardar nombre" if manual else "Guardar y buscar de nuevo")
        self.error.setText("")

    @staticmethod
    def _int_or_none(text: str):
        text = text.strip()
        return int(text) if text.isdigit() else None

    def _save(self):
        if self.use_manual.isChecked():
            from core.file_entry import apply_manual_name
            why = apply_manual_name(self.entry, self.name.text())
            if why:
                self.error.setText(why)
                return
            self.mode = "manual"
            self.accept()
            return
        det = self.entry.detected
        det["title"] = self.title.text().strip()
        det["episode"] = self._int_or_none(self.episode.text())
        if self.season is not None:
            det["season"] = self._int_or_none(self.season.text())
        # Vuelta a la plantilla: el nombre a mano deja de valer aunque no
        # se pueda reidentificar (renombrado) y new_name siga igual.
        self.entry.manual_name = ""
        self.mode = "search"
        self.accept()


class EditRemoteDirDialog(QDialog):
    """Fijar a mano la carpeta remota de destino (entry.remote_dir_override)."""

    def __init__(self, parent, entry, auto_dir: str):
        super().__init__(parent)
        self.setWindowTitle("Carpeta de destino")
        self.entry = entry
        lay = QVBoxLayout(self)
        t = QLabel(f"Carpeta remota para:\n{entry.name}")
        t.setStyleSheet("font-weight: bold;")
        t.setWordWrap(True)
        lay.addWidget(t)
        self.path = QLineEdit(entry.remote_dir_override or auto_dir)
        self.path.setMinimumWidth(380)
        lay.addWidget(self.path)
        if entry.remote_dir_override:
            hint = QLabel(f"Automático (por categoría): {auto_dir or '—'}")
            hint.setStyleSheet(f"color: {theme.PENDING_COLOR};")
            hint.setWordWrap(True)
            lay.addWidget(hint)
        row = QHBoxLayout()
        save = QPushButton("Guardar")
        save.setProperty("accent", True)
        save.clicked.connect(self._save)
        auto = QPushButton("Usar automático")
        auto.clicked.connect(self._use_auto)
        cancel = QPushButton("Cancelar")
        cancel.clicked.connect(self.reject)
        row.addStretch(1)
        for b in (save, auto, cancel):
            row.addWidget(b)
        lay.addLayout(row)

    def _save(self):
        self.entry.remote_dir_override = self.path.text().strip() or None
        self.accept()

    def _use_auto(self):
        self.entry.remote_dir_override = None
        self.accept()


class ConfirmDeleteDialog(_ChoiceDialog):
    """Antes de borrar algo DEL SERVIDOR: una vez por elemento, con ruta
    exacta, tamaño y motivo (ver _ConfirmDeleteDialog de la versión Tk)."""

    def __init__(self, parent, name: str, ftp_path: str, size_bytes: int, reason: str):
        super().__init__(parent, "Confirmar borrado", close_result=False, width=470)
        from core.fmt import fmt_size
        self.label("¿Eliminar esto del servidor?", bold=True, size=11)
        self.label(name, bold=True, selectable=True)
        self.label(ftp_path, color=theme.PENDING_COLOR, selectable=True)
        self.label(f"{fmt_size(size_bytes)} -- {reason}")
        self.label("Esta acción NO se puede deshacer.", bold=True, color=theme.ERROR_COLOR)
        self.buttons([("Cancelar", False, None), ("Sí, eliminar", True, "danger")])
