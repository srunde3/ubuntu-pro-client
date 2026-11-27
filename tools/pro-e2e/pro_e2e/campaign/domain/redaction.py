"""Replacing secret values in the files an export bundle holds.

The markers match the ones ``features/util.py`` writes into behave's logs,
so a secret looks the same whichever side removed it.
"""

from __future__ import annotations

from typing import Mapping, NamedTuple, Sequence


class SecretMarker(NamedTuple):
    """A secret value and the marker that replaces it."""

    value: bytes
    marker: bytes


def redaction_markers(secrets: Mapping[str, str]) -> tuple[SecretMarker, ...]:
    """Pair each set secret value with the marker that replaces it.

    ``secrets`` maps option names to values. The marker names every option
    that holds the value, e.g. ``<REDACTED:contract_token>``. Empty values
    are skipped. Longer values come first, so a value that contains another
    is replaced whole.
    """
    names_by_value: dict[str, list[str]] = {}
    for name, value in secrets.items():
        if value:
            names_by_value.setdefault(value, []).append(name)
    markers = [
        SecretMarker(
            value=value.encode(),
            marker="<REDACTED:{}>".format(",".join(sorted(names))).encode(),
        )
        for value, names in names_by_value.items()
    ]
    return tuple(sorted(markers, key=lambda m: len(m.value), reverse=True))


def redact(data: bytes, markers: Sequence[SecretMarker]) -> bytes:
    """``data`` with each secret value replaced by its marker."""
    for value, marker in markers:
        data = data.replace(value, marker)
    return data
