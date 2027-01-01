"""Hierarchical site, corridor, and region tagging and selector query engine.

Standalone, stdlib-only module providing Kubernetes-style label selectors and
an in-memory site tag index for multi-camera and multi-intersection deployments.

Supported selector operators (comma-separated logical AND clauses):
- Equality:       ``key=value`` (and ``key==value``)
- Inequality:     ``key!=value`` (matches when key is absent or value differs)
- Set membership: ``key in (v1, v2)``
- Set exclusion:  ``key notin (v1, v2)`` (matches when key is absent or value not in set)
- Key existence:  ``key``
- Key absence:    ``!key``
"""

from __future__ import annotations

import re
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

__all__ = [
    "TAG_MAX_LENGTH",
    "TAG_TOKEN_RE",
    "TagRequirement",
    "TagSelector",
    "TaggedSite",
    "SiteTagIndex",
    "normalize_tags",
    "parse_selector",
]

TAG_MAX_LENGTH = 63
TAG_TOKEN_RE = re.compile(r"^[a-z0-9._-]+$")

Operator = Literal["=", "!=", "in", "notin", "exists", "not_exists"]

_SET_CLAUSE_RE = re.compile(
    r"^(?P<key>[^\s()=!,]+)\s+(?P<op>in|notin)\s*\((?P<values>[^()]*)\)$"
)


def _validate_token(token: str, *, kind: str) -> str:
    """Validate that a tag/selector token is a lowercase DNS-like identifier."""
    if not token:
        raise ValueError(f"Invalid tag {kind}: must be non-empty")
    if len(token) > TAG_MAX_LENGTH:
        raise ValueError(
            f"Invalid tag {kind} {token!r}: length {len(token)} exceeds maximum {TAG_MAX_LENGTH}"
        )
    if not TAG_TOKEN_RE.fullmatch(token):
        raise ValueError(
            f"Invalid tag {kind} {token!r}: must match [a-z0-9._-]+ (lowercase DNS-like)"
        )
    return token


def _normalize_token(raw: object, *, kind: str) -> str:
    """Strip, lowercase, and validate a tag key or value."""
    if not isinstance(raw, str):
        raise TypeError(f"Tag {kind} must be a str, got {type(raw).__name__}")
    normalized = raw.strip().lower()
    return _validate_token(normalized, kind=kind)


def normalize_tags(tags: Mapping[str, str]) -> dict[str, str]:
    """Normalize and validate a mapping of site tags.

    Keys and values are stripped, lowercased, and validated to be non-empty
    strings of at most 63 characters matching ``[a-z0-9._-]+``. Raises
    ``ValueError`` if any key or value is invalid or if two distinct raw keys
    collide after normalization.

    Returns a new ``dict[str, str]`` with keys sorted lexicographically.
    """
    if not isinstance(tags, Mapping):
        raise TypeError(f"tags must be a Mapping, got {type(tags).__name__}")

    normalized: dict[str, str] = {}
    for raw_key, raw_value in tags.items():
        key = _normalize_token(raw_key, kind="key")
        value = _normalize_token(raw_value, kind="value")
        if key in normalized:
            raise ValueError(f"Duplicate tag key after normalization: {key!r}")
        normalized[key] = value

    return dict(sorted(normalized.items()))


@dataclass(frozen=True)
class TagRequirement:
    """Single atomic label selector requirement."""

    key: str
    operator: Operator
    values: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _validate_token(self.key, kind="key")
        if self.operator in ("=", "!="):
            if len(self.values) != 1:
                raise ValueError(
                    f"Operator {self.operator!r} requires exactly 1 value, got {len(self.values)}"
                )
            _validate_token(self.values[0], kind="value")
        elif self.operator in ("in", "notin"):
            if not self.values:
                raise ValueError(f"Operator {self.operator!r} requires at least 1 value")
            for val in self.values:
                _validate_token(val, kind="value")
        elif self.operator in ("exists", "not_exists"):
            if self.values:
                raise ValueError(
                    f"Operator {self.operator!r} does not accept values, got {self.values!r}"
                )
        else:
            raise ValueError(f"Unsupported selector operator: {self.operator!r}")

    def matches(self, tags: Mapping[str, str]) -> bool:
        """Return True if ``tags`` satisfies this requirement."""
        present = self.key in tags
        if self.operator == "exists":
            return present
        if self.operator == "not_exists":
            return not present
        if self.operator == "=":
            return present and tags[self.key] == self.values[0]
        if self.operator == "!=":
            return (not present) or tags[self.key] != self.values[0]
        if self.operator == "in":
            return present and tags[self.key] in self.values
        if self.operator == "notin":
            return (not present) or tags[self.key] not in self.values
        raise ValueError(f"Unsupported selector operator: {self.operator!r}")

    def __str__(self) -> str:
        if self.operator == "exists":
            return self.key
        if self.operator == "not_exists":
            return f"!{self.key}"
        if self.operator in ("=", "!="):
            return f"{self.key}{self.operator}{self.values[0]}"
        joined = ",".join(self.values)
        return f"{self.key} {self.operator} ({joined})"


@dataclass(frozen=True)
class TagSelector:
    """Conjunction (logical AND) of Kubernetes-style label requirements."""

    requirements: tuple[TagRequirement, ...] = ()

    @classmethod
    def parse(cls, expr: str) -> TagSelector:
        """Parse a selector expression string into a ``TagSelector``."""
        return parse_selector(expr)

    def matches(self, tags: Mapping[str, str]) -> bool:
        """Return True if ``tags`` matches every requirement in this selector."""
        return all(req.matches(tags) for req in self.requirements)

    def __str__(self) -> str:
        return ",".join(str(req) for req in self.requirements)


def _split_clauses(expr: str) -> list[str]:
    """Split top-level comma-separated clauses while respecting parentheses."""
    clauses: list[str] = []
    current: list[str] = []
    depth = 0

    for idx, ch in enumerate(expr):
        if ch == "(":
            if depth > 0:
                raise ValueError(
                    f"Malformed selector {expr!r}: nested '(' at position {idx}"
                )
            depth += 1
            current.append(ch)
        elif ch == ")":
            if depth == 0:
                raise ValueError(
                    f"Malformed selector {expr!r}: unmatched ')' at position {idx}"
                )
            depth -= 1
            current.append(ch)
        elif ch == "," and depth == 0:
            clause = "".join(current).strip()
            if not clause:
                raise ValueError(
                    f"Malformed selector {expr!r}: empty clause before ',' at position {idx}"
                )
            clauses.append(clause)
            current = []
        else:
            current.append(ch)

    if depth != 0:
        raise ValueError(f"Malformed selector {expr!r}: unclosed '('")

    tail = "".join(current).strip()
    if not tail:
        raise ValueError(f"Malformed selector {expr!r}: trailing ',' with empty clause")
    clauses.append(tail)
    return clauses


def _parse_clause(clause: str) -> TagRequirement:
    """Parse a single selector clause into a ``TagRequirement``."""
    if clause.startswith("!"):
        rest = clause[1:].strip()
        if not rest:
            raise ValueError(f"Malformed clause {clause!r}: missing key after '!'")
        if any(sep in rest for sep in ("=", "!", "(", ")", " ", "\t")):
            raise ValueError(
                f"Malformed clause {clause!r}: '!' negation only supports key absence ('!key')"
            )
        key = _validate_token(rest, kind="key")
        return TagRequirement(key=key, operator="not_exists")

    if "(" in clause or ")" in clause:
        match = _SET_CLAUSE_RE.fullmatch(clause)
        if not match:
            raise ValueError(
                f"Malformed set clause {clause!r}: expected 'key in (v1,v2)' or 'key notin (v1,v2)'"
            )
        key = _validate_token(match.group("key"), kind="key")
        op: Operator = "in" if match.group("op") == "in" else "notin"
        raw_values = match.group("values")
        if not raw_values.strip():
            raise ValueError(
                f"Malformed set clause {clause!r}: value list inside '()' must not be empty"
            )
        parsed_values: list[str] = []
        for raw_item in raw_values.split(","):
            item = raw_item.strip()
            if not item:
                raise ValueError(
                    f"Malformed set clause {clause!r}: empty value in value list"
                )
            parsed_values.append(_validate_token(item, kind="value"))
        deduped = tuple(dict.fromkeys(parsed_values))
        return TagRequirement(key=key, operator=op, values=deduped)

    if "!=" in clause:
        parts = clause.split("!=")
        if len(parts) != 2:
            raise ValueError(f"Malformed inequality clause {clause!r}: multiple '!=' operators")
        raw_key, raw_val = parts[0].strip(), parts[1].strip()
        if not raw_key or not raw_val:
            raise ValueError(
                f"Malformed inequality clause {clause!r}: expected 'key!=value'"
            )
        if "=" in raw_key or "=" in raw_val:
            raise ValueError(f"Malformed inequality clause {clause!r}: unexpected '='")
        return TagRequirement(
            key=_validate_token(raw_key, kind="key"),
            operator="!=",
            values=(_validate_token(raw_val, kind="value"),),
        )

    if "==" in clause:
        parts = clause.split("==")
        if len(parts) != 2:
            raise ValueError(f"Malformed equality clause {clause!r}: multiple '==' operators")
        raw_key, raw_val = parts[0].strip(), parts[1].strip()
        if not raw_key or not raw_val:
            raise ValueError(f"Malformed equality clause {clause!r}: expected 'key==value'")
        if "=" in raw_key or "=" in raw_val:
            raise ValueError(f"Malformed equality clause {clause!r}: unexpected '='")
        return TagRequirement(
            key=_validate_token(raw_key, kind="key"),
            operator="=",
            values=(_validate_token(raw_val, kind="value"),),
        )

    if "=" in clause:
        parts = clause.split("=")
        if len(parts) != 2:
            raise ValueError(f"Malformed equality clause {clause!r}: multiple '=' operators")
        raw_key, raw_val = parts[0].strip(), parts[1].strip()
        if not raw_key or not raw_val:
            raise ValueError(f"Malformed equality clause {clause!r}: expected 'key=value'")
        return TagRequirement(
            key=_validate_token(raw_key, kind="key"),
            operator="=",
            values=(_validate_token(raw_val, kind="value"),),
        )

    if any(ch.isspace() for ch in clause):
        raise ValueError(
            f"Malformed clause {clause!r}: unexpected whitespace or unknown operator"
        )

    key = _validate_token(clause, kind="key")
    return TagRequirement(key=key, operator="exists")


def parse_selector(expr: str) -> TagSelector:
    """Parse a Kubernetes-style label selector string into a ``TagSelector``.

    An empty or whitespace-only string returns an empty ``TagSelector`` that
    matches all sites. Raises ``ValueError`` with a descriptive diagnostic for
    malformed expressions.
    """
    if not isinstance(expr, str):
        raise TypeError(f"selector expression must be a str, got {type(expr).__name__}")
    stripped = expr.strip()
    if not stripped:
        return TagSelector()
    clauses = _split_clauses(stripped)
    requirements = tuple(_parse_clause(clause) for clause in clauses)
    return TagSelector(requirements=requirements)


def _validate_site_id(site_id: str) -> str:
    if not isinstance(site_id, str):
        raise TypeError(f"site_id must be a str, got {type(site_id).__name__}")
    cleaned = site_id.strip()
    if not cleaned:
        raise ValueError("site_id must be a non-empty string")
    return cleaned


@dataclass(frozen=True)
class TaggedSite:
    """A traffic intersection/camera site paired with its normalized tags."""

    site_id: str
    tags: dict[str, str]

    def __post_init__(self) -> None:
        cleaned_id = _validate_site_id(self.site_id)
        normalized = normalize_tags(self.tags)
        object.__setattr__(self, "site_id", cleaned_id)
        object.__setattr__(self, "tags", normalized)


class SiteTagIndex:
    """Thread-safe in-memory index of tagged sites supporting selector queries."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._sites: dict[str, dict[str, str]] = {}

    def upsert(self, site_id: str, tags: Mapping[str, str]) -> TaggedSite:
        """Insert or replace the tag set for ``site_id``."""
        site = TaggedSite(site_id=site_id, tags=dict(tags) if isinstance(tags, Mapping) else tags)
        with self._lock:
            self._sites[site.site_id] = dict(site.tags)
        return TaggedSite(site_id=site.site_id, tags=dict(site.tags))

    def remove(self, site_id: str) -> bool:
        """Remove ``site_id`` from the index. Returns True if it existed."""
        cleaned = _validate_site_id(site_id)
        with self._lock:
            return self._sites.pop(cleaned, None) is not None

    def get(self, site_id: str) -> TaggedSite | None:
        """Return a copy of the ``TaggedSite`` for ``site_id``, or None."""
        cleaned = _validate_site_id(site_id)
        with self._lock:
            tags = self._sites.get(cleaned)
            if tags is None:
                return None
            return TaggedSite(site_id=cleaned, tags=dict(tags))

    def all_sites(self) -> list[TaggedSite]:
        """Return all indexed sites sorted by ``site_id``."""
        with self._lock:
            return [
                TaggedSite(site_id=sid, tags=dict(tags))
                for sid, tags in sorted(self._sites.items())
            ]

    def query(self, selector: TagSelector | str | None = None) -> list[str]:
        """Return sorted ``site_id``s matching ``selector``.

        ``selector`` may be a ``TagSelector``, a selector expression ``str``, or
        ``None`` (which matches all indexed sites).
        """
        if selector is None:
            parsed = TagSelector()
        elif isinstance(selector, str):
            parsed = parse_selector(selector)
        elif isinstance(selector, TagSelector):
            parsed = selector
        else:
            raise TypeError(
                f"selector must be TagSelector, str, or None, got {type(selector).__name__}"
            )

        with self._lock:
            return sorted(
                sid for sid, tags in self._sites.items() if parsed.matches(tags)
            )

    def group_by(
        self,
        tag_key: str,
        *,
        include_untagged: bool = False,
        untagged_label: str = "_untagged",
    ) -> dict[str, list[str]]:
        """Group indexed ``site_id``s by the value of ``tag_key``.

        By default, sites that do not define ``tag_key`` are omitted. Pass
        ``include_untagged=True`` to include them under ``untagged_label``.
        Keys and site ID lists are returned in deterministic sorted order.
        """
        key = _normalize_token(tag_key, kind="key")
        groups: dict[str, list[str]] = {}
        with self._lock:
            for sid, tags in self._sites.items():
                if key in tags:
                    groups.setdefault(tags[key], []).append(sid)
                elif include_untagged:
                    groups.setdefault(untagged_label, []).append(sid)
        return {val: sorted(sids) for val, sids in sorted(groups.items())}

    def tag_summary(self) -> dict[str, dict[str, int]]:
        """Return ``{tag_key: {tag_value: site_count}}`` across all sites."""
        summary: dict[str, dict[str, int]] = {}
        with self._lock:
            for tags in self._sites.values():
                for key, value in tags.items():
                    bucket = summary.setdefault(key, {})
                    bucket[value] = bucket.get(value, 0) + 1
        return {
            key: dict(sorted(counts.items()))
            for key, counts in sorted(summary.items())
        }

    def __len__(self) -> int:
        with self._lock:
            return len(self._sites)

    def __contains__(self, site_id: object) -> bool:
        if not isinstance(site_id, str):
            return False
        with self._lock:
            return site_id.strip() in self._sites
