"""Presentacion en terminal del gestor de subtitulos (`misflix subs ...`)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path

from rich.table import Table

from misflix.ui.theme import console

# Etiqueta legible y color de cada estado (ver `SubtitleStatus`).
STATUS_LABELS: dict[str, tuple[str, str]] = {
    "audio_es": ("Tiene doblaje en español", "pista"),
    "sub_es_incrustado": ("Trae subtítulos en español incrustados", "pista"),
    "release_es": ("El nombre indica español (doblado/subtitulado)", "pista"),
    "subs_quemados": ("Subtítulos en español quemados en la imagen", "pista"),
    "ok": ("Subtítulo existente verificado", "exito"),
    "corregido": ("Subtítulo existente resincronizado", "exito"),
    "descargado": ("Subtítulo bajado y verificado", "exito"),
    "dudoso": ("Verificación no concluyente", "aviso"),
    "pendiente": ("Falta bajar (subdivx no disponible)", "aviso"),
    "no_encontrado": ("Ningún candidato verificó", "error"),
    "sin_referencia": ("Sin subtítulo ni audio para verificar", "error"),
    "error": ("Error", "error"),
}


def show_counts(counts: Mapping[str, int], title: str) -> None:
    """Tabla con la cantidad de videos por estado.

    Args:
        counts: Estado -> cantidad.
        title: Titulo de la tabla.
    """
    table = Table(title=title, border_style="borde", header_style="encabezado")
    table.add_column("Estado")
    table.add_column("Videos", justify="right")
    for status, (label, style) in STATUS_LABELS.items():
        if counts.get(status):
            table.add_row(f"[{style}]{label}[/{style}]", str(counts[status]))
    for status, count in counts.items():
        if status not in STATUS_LABELS:
            table.add_row(status, str(count))
    console.print(table)


def show_videos(rows: Sequence[tuple[str, str, str]], title: str) -> None:
    """Tabla de videos con su estado y detalle.

    Args:
        rows: `(ruta, estado, detalle)` por video.
        title: Titulo de la tabla.
    """
    if not rows:
        return
    table = Table(title=title, border_style="borde", header_style="encabezado")
    table.add_column("Video", overflow="fold")
    table.add_column("Estado", no_wrap=True)
    table.add_column("Detalle", overflow="fold")
    for path, status, detail in rows:
        label, style = STATUS_LABELS.get(status, (status, ""))
        table.add_row(_short(path), f"[{style}]{status}[/{style}]" if style else status, detail)
    console.print(table)


def show_actions(rows: Sequence[tuple[str, str, str | None, str | None, str]]) -> None:
    """Tabla de los ultimos cambios hechos en la biblioteca.

    Args:
        rows: `(cuando, accion, archivo, respaldo, detalle)`.
    """
    if not rows:
        return
    table = Table(title="Últimos cambios", border_style="borde", header_style="encabezado")
    table.add_column("Cuándo", no_wrap=True)
    table.add_column("Acción", no_wrap=True)
    table.add_column("Archivo", overflow="fold")
    table.add_column("Respaldo / detalle", overflow="fold")
    for at, action, file, backup, detail in rows:
        table.add_row(
            at.replace("T", " ")[:19], action, _short(file or ""), f"→ {_short(backup)}" if backup else detail
        )
    console.print(table)


def info(message: str) -> None:
    """Imprime una linea de progreso.

    Args:
        message: Texto.
    """
    console.print(message, highlight=False)


def _short(path: str) -> str:
    parts = Path(path).parts
    return str(Path(*parts[-3:])) if len(parts) > 3 else path
