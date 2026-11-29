from __future__ import annotations

from misflix.core.models import MediaKind

_KIND_LABELS = {
    MediaKind.MOVIE: "Película",
    MediaKind.SERIES: "Serie",
    MediaKind.BOOK: "Libro",
}


def kind_label(kind: MediaKind) -> str:
    """Nombre en español de un tipo de contenido, para mostrar al usuario.

    `MediaKind` guarda valores en inglés (`movie`, `series`, `book`) porque
    son identificadores internos; en pantalla tienen que leerse en español.

    Args:
        kind: Tipo de contenido.

    Returns:
        El nombre para mostrar, ej. "Película".
    """
    return _KIND_LABELS.get(kind, kind.value)
