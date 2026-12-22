"""Structured records of conversions that differ from the PSD."""

import enum
import logging
import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType

logger = logging.getLogger(__name__)

DetailValue = str | float | int

DIAGNOSTICS_ATTRIBUTE = "data-psd2svg-diagnostics"


def _canonical(value: DetailValue) -> tuple[str, object]:
    """Hashable form in which equal numbers match and NaN equals NaN."""
    if isinstance(value, str):
        return ("str", value)
    if isinstance(value, float):
        if math.isnan(value):
            return ("num", "nan")
        if value.is_integer():
            return ("num", int(value))
    return ("num", value)


class Severity(enum.IntEnum):
    """How a diagnostic affects the output."""

    NOTE = 0
    """Expected limitation or approximation; the output differs in a known way."""
    WARNING = 1
    """The output is likely wrong and the user can act on it."""
    ERROR = 2
    """Part of the PSD is missing from the output."""


CATEGORIES: frozenset[str] = frozenset(
    {
        "adjustment",
        "blend",
        "effect",
        "fill",
        "font",
        "gradient",
        "layer",
        "shape",
        "stroke",
        "text",
    }
)
"""Every ``Diagnostic.category`` that a conversion can produce."""

LOG_LEVELS: dict[Severity, int] = {
    Severity.NOTE: logging.DEBUG,
    Severity.WARNING: logging.WARNING,
    Severity.ERROR: logging.ERROR,
}


@dataclass(frozen=True)
class Diagnostic:
    """One conversion case that the SVG cannot reproduce faithfully.

    Attributes:
        code: Stable kebab-case identifier of the case; its first segment is the
            ``category``.
        severity: Whether the case is a note, a warning or an error.
        message: Human-readable description.
        layer: Name of the layer being converted, if any.
        layer_path: Index path from the document root to the layer, counting every
            sibling including clipping and hidden layers. Unique even when layer
            names repeat.
        detail: Case-specific values; read-only.
    """

    code: str
    severity: Severity
    message: str
    layer: str | None = None
    layer_path: tuple[int, ...] | None = None
    detail: Mapping[str, DetailValue] = field(
        default_factory=dict, hash=False, compare=True
    )

    def __post_init__(self) -> None:
        object.__setattr__(self, "detail", MappingProxyType(dict(self.detail)))

    @property
    def category(self) -> str:
        """Area of the case: the leading segment of ``code``, such as ``font``."""
        return self.code.partition("-")[0]

    def _key(self) -> tuple[object, ...]:
        return (
            self.code,
            self.layer_path,
            tuple(sorted((k, _canonical(v)) for k, v in self.detail.items())),
        )


class DiagnosticCollector:
    """Ordered collection of diagnostics, deduplicated by case and layer."""

    def __init__(self, existing: Iterable[Diagnostic] = ()) -> None:
        """Start with already-recorded diagnostics, which are not logged again."""
        self._items: list[Diagnostic] = []
        self._seen: set[tuple[object, ...]] = set()
        for diagnostic in existing:
            if diagnostic._key() not in self._seen:
                self._seen.add(diagnostic._key())
                self._items.append(diagnostic)

    def add(self, diagnostic: Diagnostic) -> bool:
        """Record a diagnostic and log it; return False if it is a duplicate."""
        key = diagnostic._key()
        if key in self._seen:
            return False
        self._seen.add(key)
        self._items.append(diagnostic)
        where = f" [layer '{diagnostic.layer}']" if diagnostic.layer else ""
        logger.log(
            LOG_LEVELS[diagnostic.severity],
            "%s: %s%s",
            diagnostic.code,
            diagnostic.message,
            where,
        )
        return True

    @property
    def items(self) -> list[Diagnostic]:
        """The recorded diagnostics, in report order."""
        return list(self._items)
