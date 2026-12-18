"""The one parser of git config bytes in the Hub.

It keeps every value of a multi-valued key, in file order, and each
logical line's byte span, so an edit can rewrite chosen lines while every
other byte stays identical. Includes are reported, never followed.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .errors import GitSafetyError, ReadRefusalCause


@dataclass(frozen=True)
class ConfigEntry:
    """One key/value line, with the byte span of its whole logical line."""

    section: bytes
    subsection: bytes | None
    key: bytes
    value: bytes
    span: tuple[int, int]


@dataclass(frozen=True)
class ConfigHeader:
    """One section header line, with the byte span of its whole logical line."""

    section: bytes
    subsection: bytes | None
    span: tuple[int, int]
    dotted: bool = False


@dataclass(frozen=True)
class ConfigDocument:
    """A parsed git config: every entry and header, in file order."""

    entries: tuple[ConfigEntry, ...]
    headers: tuple[ConfigHeader, ...]

    def values(
        self, section: bytes, subsection: bytes | None, key: bytes
    ) -> tuple[bytes, ...]:
        """Every value for the key, in file order."""
        wanted_section = section.lower()
        wanted_key = key.lower()
        return tuple(
            entry.value
            for entry in self.entries
            if entry.section == wanted_section
            and entry.subsection == subsection
            and entry.key == wanted_key
        )

    def last(
        self, section: bytes, subsection: bytes | None, key: bytes
    ) -> bytes | None:
        """Git's single-value reading: the last value, or ``None``."""
        found = self.values(section, subsection, key)
        return found[-1] if found else None

    @property
    def has_include(self) -> bool:
        """Whether an ``include`` or ``includeIf`` section is present."""
        return any(
            header.section in (b"include", b"includeif") for header in self.headers
        )


def _unescape(value: bytes) -> bytes:
    escapes = {b"\\": b"\\", b'"': b'"', b"n": b"\n", b"t": b"\t", b"b": b"\b"}
    out = bytearray()
    iterator = iter(range(len(value)))
    for pos in iterator:
        char = value[pos : pos + 1]
        if char == b"\\" and pos + 1 < len(value):
            out += escapes.get(value[pos + 1 : pos + 2], value[pos + 1 : pos + 2])
            _ = next(iterator, None)
        else:
            out += char
    return bytes(out)


def _logical_lines(data: bytes) -> list[tuple[bytes, tuple[int, int]]]:
    """Split into logical lines (continuations joined) with byte spans."""
    physical: list[tuple[bytes, int, int]] = []
    pos = 0
    while pos < len(data):
        newline = data.find(b"\n", pos)
        if newline == -1:
            physical.append((data[pos:], pos, len(data)))
            break
        physical.append((data[pos:newline], pos, newline + 1))
        pos = newline + 1
    lines: list[tuple[bytes, tuple[int, int]]] = []
    pending = b""
    start = 0
    continuing = False
    for raw, line_start, line_end in physical:
        if not continuing:
            start = line_start
        stripped = raw.strip()
        trailing = len(stripped) - len(stripped.rstrip(b"\\"))
        if trailing % 2 == 1:
            pending += stripped[:-1]
            continuing = True
            continue
        pending += stripped
        lines.append((pending, (start, line_end)))
        pending = b""
        continuing = False
    if continuing:
        # A continuation at end of file: the joined text is the last line.
        # Its span ends at the last physical line's end.
        lines.append((pending, (start, physical[-1][2])))
    return lines


def parse_config(data: bytes, path: Path) -> ConfigDocument:
    """Parse git config syntax; anything unparsable is corrupt."""
    entries: list[ConfigEntry] = []
    headers: list[ConfigHeader] = []
    current: tuple[bytes, bytes | None] | None = None
    try:
        for line, span in _logical_lines(data):
            if not line or line[:1] in (b"#", b";"):
                continue
            if line[:1] == b"[":
                if not line.endswith(b"]"):
                    raise ValueError("malformed section header")
                inner = line[1:-1].strip()
                if b'"' in inner:
                    name, _, quoted = inner.partition(b'"')
                    name = name.strip().lower()
                    if not quoted.endswith(b'"'):
                        raise ValueError("malformed subsection")
                    subsection = _unescape(quoted[:-1])
                    headers.append(ConfigHeader(name, subsection, span, False))
                    current = (name, subsection)
                else:
                    name = inner.lower()
                    if not name or b" " in name or b"\t" in name:
                        raise ValueError("malformed section header")
                    headers.append(ConfigHeader(name, None, span, b"." in name))
                    current = (name, None)
                continue
            if current is None:
                raise ValueError("key outside any section")
            if b"=" in line:
                key, _, value = line.partition(b"=")
                key = key.strip().lower()
                value = value.strip()
                if value[:1] == b'"':
                    if len(value) < 2 or not value.endswith(b'"'):
                        raise ValueError("malformed quoted value")
                    value = _unescape(value[1:-1])
                else:
                    for marker in (b" ;", b"\t;", b" #", b"\t#"):
                        cut, found, _ = value.partition(marker)
                        if found:
                            value = cut.strip()
                            break
            else:
                key, value = line.strip().lower(), b"true"
            if not key or b" " in key or b"\t" in key:
                raise ValueError("malformed key")
            entries.append(ConfigEntry(current[0], current[1], key, value, span))
    except (ValueError, IndexError) as exc:
        raise GitSafetyError(
            ReadRefusalCause.CORRUPT, path, f"malformed config: {exc}"
        ) from exc
    return ConfigDocument(tuple(entries), tuple(headers))
