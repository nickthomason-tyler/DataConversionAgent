"""Lane 1 — deterministic matching.

Claims a mapping only when normalization produces exactly one candidate from
the section's destination pick list, and (for two-column destinations) the
pair passes the cascade constraint. Everything else is left for the
model-assisted lane or a human. Every claimed value is the byte-exact string
from the pick list, so the conversion tool's exact-match import is safe.

Per-client conventions (e.g. New World Permitting sort-order prefixes that
carry meaning, like 1C- = commercial) are supplied as a token_map rule pack —
a small YAML a consultant confirms once per client.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .model import Proposal, Section, SourceRow

# Domain abbreviation expansions common in legacy permitting systems
# (incl. New World Permitting). Deterministic, token-level, applied at the
# strongest normalization level only.
ABBREV = {
    "com": "commercial",
    "comm": "commercial",
    "res": "residential",
    "bldg": "building",
    "bld": "building",
    "elec": "electrical",
    "mech": "mechanical",
    "plmb": "plumbing",
    "plum": "plumbing",
    "demo": "demolition",
    "add": "addition",
    "alt": "alteration",
    "insp": "inspection",
    "cert": "certificate",
    "occ": "occupancy",
    "lic": "license",
    "reg": "registration",
    "irr": "irrigation",
    "pp": "private provider",
    "rev": "revision",
    "temp": "temporary",
    "misc": "miscellaneous",
    "equip": "equipment",
    "gen": "generator",
}

_PUNCT = re.compile(r"[-_/&.,()+:;]+")
_WS = re.compile(r"\s+")
_ORDER_PREFIX = re.compile(r"^\d+[a-z]{0,4}$")  # sort/code tokens like 1, 1c, 330

LEVELS = {1: "exact", 2: "normalized", 3: "abbrev"}


@dataclass(frozen=True)
class DeterministicPart:
    """One destination value resolved without a model-assisted match."""

    value: str
    method: str
    confidence: float = 1.0


def _nonblank_candidates(candidates: list[str]) -> list[str]:
    """Retain exact configured values while excluding blank placeholders."""
    return [candidate for candidate in candidates if candidate.strip()]


class Matcher:
    def __init__(self, token_map: dict[str, str] | None = None):
        self.token_map = {**ABBREV, **{k.casefold(): v for k, v in (token_map or {}).items()}}

    def norm(self, value: str, level: int) -> str:
        s = _WS.sub(" ", value.casefold().strip())
        if level >= 2:
            s = _WS.sub(" ", _PUNCT.sub(" ", s)).strip()
        if level >= 3:
            tokens: list[str] = []
            for t in s.split(" "):
                if not t:
                    continue
                if t in self.token_map:
                    tokens.extend(self.token_map[t].split(" "))
                elif _ORDER_PREFIX.match(t):
                    continue  # unmapped sort/code token
                else:
                    tokens.append(t)
            # dedupe (order-preserving) so joined source columns like
            # "1C-ELEC 1COM-ELECTRICAL" collapse to "commercial electrical"
            seen: set[str] = set()
            deduplicated: list[str] = []
            for token in tokens:
                if token not in seen:
                    seen.add(token)
                    deduplicated.append(token)
            s = " ".join(deduplicated)
        return s

    def match_one(
        self, value: str, candidates: list[str], max_level: int
    ) -> tuple[str, str] | None:
        """Return (candidate, method) when exactly one candidate matches."""
        if not value.strip():
            return None
        for level in range(1, max_level + 1):
            idx: dict[str, list[str]] = {}
            for c in _nonblank_candidates(candidates):
                idx.setdefault(self.norm(c, level), []).append(c)
            hits = set(idx.get(self.norm(value, level), []))
            if len(hits) == 1:
                return next(iter(hits)), LEVELS[level]
            if len(hits) > 1:
                return None  # ambiguous; stronger levels only blur further
        return None

    def match_first(
        self, values: list[str], candidates: list[str], max_level: int
    ) -> tuple[str, str] | None:
        for v in values:
            m = self.match_one(v, candidates, max_level)
            if m:
                return m
        return None

    def match_subset(self, value: str, candidates: list[str]) -> tuple[str, str] | None:
        """Unique candidate whose tokens are a subset of the source tokens.

        Used only on cascade-constrained pools (the qualifier column), where
        the source tuple restates type + qualifier, e.g. source
        "1C-ELEC / 1COM-ELECTRICAL" -> pool candidate "Commercial".
        """
        src_tokens = set(self.norm(value, 3).split())
        if not src_tokens:
            return None
        hits = []
        for c in candidates:
            c_tokens = set(self.norm(c, 3).split())
            if c_tokens and c_tokens <= src_tokens:
                hits.append(c)
        if len(set(hits)) == 1:
            return hits[0], "subset"
        return None


def _child_candidates(section: Section, parent: str) -> list[str]:
    """Return the exact configured child pool for an accepted parent."""
    if section.cascade:
        return _nonblank_candidates(section.cascade.get(parent, []))
    candidates = section.dest_lists[1] if len(section.dest_lists) > 1 else []
    return _nonblank_candidates(candidates)


def resolve_row_parts(
    section: Section,
    row: SourceRow,
    token_map: dict[str, str] | None = None,
    *,
    max_level: int = 3,
) -> tuple[DeterministicPart | None, ...]:
    """Resolve each deterministic destination part without materializing a proposal.

    The returned tuple is aligned to ``section.dst_cols``. A two-column
    child is matched only against the resolved parent's cascade pool.
    """
    n_dst = len(section.dst_cols)
    unresolved = (None,) * n_dst
    if not section.dest_lists:
        return unresolved

    matcher = Matcher(token_map)
    if section.title.lower() in {"users"}:
        max_level = 1

    src = [value for value in row.values if value]
    if not src:
        return unresolved

    if n_dst == 1:
        match = matcher.match_first([" ".join(src), *src], section.dest_lists[0], max_level)
        if not match:
            return unresolved
        return (DeterministicPart(*match),)

    if n_dst != 2 or len(section.dest_lists) < 2:
        return unresolved

    lead = src[:-1] if len(src) > 1 else src
    parent = matcher.match_first([" ".join(lead), *reversed(src)], section.dest_lists[0], max_level)
    if not parent:
        return unresolved

    parent_part = DeterministicPart(*parent)
    pool = _child_candidates(section, parent_part.value)
    child: tuple[str, str] | None
    if len(pool) == 1:
        child = (pool[0], "cascade-single")
    else:
        child = matcher.match_first(
            [src[-1], " ".join(src)], pool, max_level
        ) or matcher.match_subset(" ".join(src), pool)
    if not child:
        return (parent_part, None)
    if child[0] not in pool:
        return (parent_part, None)
    return (parent_part, DeterministicPart(*child))


def run(section: Section, max_level: int = 3, token_map: dict[str, str] | None = None) -> None:
    """Populate section.proposals with deterministic matches."""
    if not section.dest_lists:
        return
    for row in section.rows:
        if row.has_occupied_destination() or row.row_idx in section.proposals:
            continue  # already mapped by a human or settled by a stronger lane
        parts = resolve_row_parts(section, row, token_map, max_level=max_level)
        if not parts or any(part is None for part in parts):
            continue

        resolved = tuple(part for part in parts if part is not None)
        methods = [part.method for part in resolved]
        method = methods[0] if len(set(methods)) == 1 else "+".join(methods)
        section.proposals[row.row_idx] = Proposal(
            dest=tuple(part.value for part in resolved),
            method=method,
            confidence=1.0,
            note=f"mapped (100%): deterministic {method} match",
        )


def stats(section: Section) -> dict:
    total = len(section.rows)
    pre = sum(1 for r in section.rows if r.has_occupied_destination())
    auto = len(section.proposals)
    return {
        "section": section.key,
        "rows": total,
        "premapped": pre,
        "auto": auto,
        "remaining": total - pre - auto,
    }
