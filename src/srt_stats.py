"""Auslesen der SRT-Statistik von ``srtsink`` (GStreamer).

Hintergrund: ``srtsink`` liefert die Statistik als verschachtelte GstStructure::

    application/x-srt-statistics, callers=(GValueArray)< "...<Struktur je Caller>..." >,
                                  bytes-sent-total=(guint64)123;

Der innere Teil wird beim Serialisieren (``to_string()``) mit Backslashes
maskiert (``packets-sent\\=\\(gint64\\)714``). Ein Regex, der nur die
unmaskierte Form kennt, findet dann ausschließlich ``bytes-sent-total`` und
damit nie ``packets-sent`` - der Regler hielte dann dauerhaft "kein Client
verbunden". Gemessen mit GStreamer 1.24.2.

Deshalb wird primär strukturell gelesen (``Structure.get_value("callers")``)
und nur bei Fehlern auf einen Regex zurückgefallen, der die Maskierung kennt.
Das Modul ist ohne ``gi`` importierbar (Tests); Structure-Objekte werden nur
per Duck-Typing angesprochen.
"""
from __future__ import annotations

import re

MARKER = "application/x-srt-statistics"

# name\=\(type\)value  - Backslashes (beliebig viele) sind optional.
_FIELD_RE = re.compile(
    r"([a-z][a-z0-9-]*)\\*=\\*\(\w+\\*\)\\*([-+]?[0-9.]+(?:[eE][-+]?[0-9]+)?)"
)
# Felder der äußeren Struktur, die nicht zu einem Caller gehören.
_OUTER_FIELDS = {"bytes-sent-total"}


def callers_from_text(text: str) -> list[dict[str, float]]:
    """Fallback: Caller-Statistiken aus dem serialisierten String ziehen."""
    callers: list[dict[str, float]] = []
    # Teil 0 ist leer, Teil 1 der Kopf der äußeren Struktur, ab Teil 2 je ein Caller.
    for chunk in text.split(MARKER)[1:]:
        fields = {}
        for name, value in _FIELD_RE.findall(chunk):
            if name in _OUTER_FIELDS:
                continue
            fields.setdefault(name, float(value))
        if "packets-sent" in fields:
            callers.append(fields)
    return callers


def _structure_to_dict(struct) -> dict[str, float]:
    out: dict[str, float] = {}
    for i in range(struct.n_fields()):
        name = struct.nth_field_name(i)
        value = struct.get_value(name)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            out[name] = float(value)
    return out


def read_callers(stats_structure) -> list[dict[str, float]]:
    """Liste der verbundenen Caller (je ein Dict mit numerischen Feldern).

    Leere Liste = kein Client verbunden (oder Statistik nicht lesbar).
    """
    if stats_structure is None:
        return []
    try:
        raw = stats_structure.get_value("callers")
        if raw is None:
            return []
        callers = [_structure_to_dict(item) for item in raw]
        return [c for c in callers if "packets-sent" in c]
    except Exception:  # noqa: BLE001 - ältere PyGObject/GStreamer-Kombinationen
        return callers_from_text(stats_structure.to_string())


def select_primary(callers: list[dict[str, float]]) -> dict[str, float] | None:
    """Der Caller mit den meisten gesendeten Paketen (= am längsten verbunden).

    Die Reihenfolge der Liste ist NICHT nach Verbindungszeit sortiert
    (gemessen: der später verbundene Caller kann vorn stehen). Deshalb
    nicht blind ``callers[0]`` nehmen.
    """
    if not callers:
        return None
    return max(callers, key=lambda c: c.get("packets-sent", 0.0))
