"""Structured records of conversions that differ from the PSD."""

import contextlib
import enum
import logging
import math
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType

logger = logging.getLogger(__name__)

DetailValue = str | float | int

DIAGNOSTICS_ATTRIBUTE = "data-psd2svg-diagnostics"

MAX_LOG_EXAMPLES = 3
"""Examples listed in the log line that summarizes repeated warnings."""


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


def _line(diagnostic: Diagnostic) -> str:
    """Log line for a single diagnostic."""
    where = f" [layer '{diagnostic.layer}']" if diagnostic.layer else ""
    return f"{diagnostic.code}: {diagnostic.message}{where}"


def _example(diagnostic: Diagnostic) -> str:
    """Short label telling a diagnostic apart from others of the same code."""
    detail = diagnostic.detail
    if "font" in detail:
        target = detail.get("resolved", detail.get("actual"))
        return f"{detail['font']} -> {target}" if target else str(detail["font"])
    if diagnostic.layer is None:
        return diagnostic.message
    for key in ("adjustment", "effect", "reason", "kind", "warp_style"):
        if key in detail:
            return f"'{diagnostic.layer}': {detail[key]}"
    return f"'{diagnostic.layer}'"


def _summary(group: list[Diagnostic]) -> str:
    """Log line for diagnostics that share a code."""
    first = group[0]
    if len(group) == 1:
        return _line(first)
    same_message = all(d.message == first.message for d in group)
    if same_message:
        examples = [f"'{d.layer}'" for d in group if d.layer]
    else:
        examples = [_example(d) for d in group]
    examples = list(dict.fromkeys(examples))
    if len(examples) > MAX_LOG_EXAMPLES:
        examples = examples[:MAX_LOG_EXAMPLES] + ["..."]
    listed = ", ".join(examples)
    if not same_message:
        return (
            f"{first.code}: {len(group)} occurrences ({listed}); first: {first.message}"
        )
    if listed:
        listed = f": {listed}"
    return f"{first.code}: {first.message} ({len(group)} occurrences{listed})"


class DiagnosticCollector:
    """Ordered collection of diagnostics, deduplicated by case and layer."""

    def __init__(self, existing: Iterable[Diagnostic] = ()) -> None:
        """Start with already-recorded diagnostics, which are not logged again."""
        self._items: list[Diagnostic] = []
        self._grouping = 0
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
        level = LOG_LEVELS[diagnostic.severity]
        if self._grouping and diagnostic.severity == Severity.WARNING:
            level = logging.DEBUG
        logger.log(level, "%s", _line(diagnostic))
        return True

    @contextlib.contextmanager
    def group_warnings(self) -> Iterator[None]:
        """Log the warnings added inside the block as one line per code.

        Each occurrence is logged at ``DEBUG``; the summaries are logged on exit,
        also when the block raises.
        """
        start = len(self._items)
        self._grouping += 1
        try:
            yield
        finally:
            self._grouping -= 1
            groups: dict[str, list[Diagnostic]] = {}
            for diagnostic in self._items[start:]:
                if diagnostic.severity == Severity.WARNING:
                    groups.setdefault(diagnostic.code, []).append(diagnostic)
            for group in groups.values():
                logger.warning("%s", _summary(group))

    @property
    def items(self) -> list[Diagnostic]:
        """The recorded diagnostics, in report order."""
        return list(self._items)
