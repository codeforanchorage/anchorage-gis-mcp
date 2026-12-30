"""Reading a street address the way MOA's address-point layer stores it.

Addresses_Hosted keeps an address in parts -- HOUSE_NUMBER (integer),
PREFIX_DIRECTIONAL, STREET_NAME (bare, upper case), STREET_TYPE
(abbreviated), UNIT_TYPE / UNIT_ID -- and one row per unit. A caller has
"632 West 6th Avenue, Suite 150, Anchorage, AK 99501". Everything here
is pure: text in, parts and candidate matches out. The plugin does the
querying.

What makes this more than a split on spaces, all from the live layer:
street names that end in a street type ("BAXTER TERRACE", "ARCTIC SPUR",
"KING'S WAY" DR), names that begin with a direction ("NORTH STAR"),
streets named for a letter that is also a direction ("E ST", "N ST"),
and a city that is also a street ("EAGLE RIVER" RD). So the parse keeps
every reading that could be right and the match decides between them.
"""

import difflib
import math
import re
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Tuple

DIRECTIONS = {
    "N": "N", "NORTH": "N",
    "S": "S", "SOUTH": "S",
    "E": "E", "EAST": "E",
    "W": "W", "WEST": "W",
}

# Every STREET_TYPE the layer uses (2026-12-07), and what people write.
STREET_TYPES = {
    "AVE": "AVE", "AVENUE": "AVE", "AV": "AVE",
    "BLVD": "BLVD", "BOULEVARD": "BLVD",
    "BND": "BND", "BEND": "BND",
    "CIR": "CIR", "CIRCLE": "CIR",
    "CT": "CT", "COURT": "CT",
    "DR": "DR", "DRIVE": "DR",
    "HWY": "HWY", "HIGHWAY": "HWY",
    "LN": "LN", "LANE": "LN",
    "LOOP": "LOOP",
    "PKWY": "PKWY", "PARKWAY": "PKWY", "PKY": "PKWY",
    "PL": "PL", "PLACE": "PL",
    "RD": "RD", "ROAD": "RD",
    "SPUR": "SPUR",
    "ST": "ST", "STREET": "ST", "STR": "ST",
    "TER": "TER", "TERRACE": "TER",
    "TRL": "TRL", "TRAIL": "TRL",
    "WAY": "WAY",
}

# Words that introduce a unit, mapped to nothing: only the id after
# them is matched (the layer's UNIT_TYPE vocabulary -- APT, STE, UNIT,
# BLDG, TRLR, COND, ... -- is not what callers write).
UNIT_WORDS = frozenset(
    {
        "APT", "APARTMENT", "STE", "SUITE", "UNIT", "BLDG", "BUILDING",
        "TRLR", "TRAILER", "SPC", "SPACE", "LOT", "RM", "ROOM", "NO",
        "COND", "CONDO", "DUPL", "HNGR", "HANGAR", "FL", "FLOOR",
    }
)

# Places a caller may append after the street. Longest first.
CITIES = (
    ("JOINT", "BASE", "ELMENDORF", "RICHARDSON"),
    ("PETERS", "CREEK"),
    ("EAGLE", "RIVER"),
    ("BIRD", "CREEK"),
    ("ANCHORAGE",),
    ("CHUGIAK",),
    ("GIRDWOOD",),
    ("EKLUTNA",),
    ("INDIAN",),
    ("PORTAGE",),
    ("JBER",),
)

_ORDINAL_RE = re.compile(r"^(\d+)(ST|ND|RD|TH)?$")


def _ordinal(n: int) -> str:
    if 10 <= n % 100 <= 13:
        return f"{n}TH"
    return str(n) + {1: "ST", 2: "ND", 3: "RD"}.get(n % 10, "TH")


def loose(name: Any) -> str:
    """A street name reduced to what survives spelling habits:
    O'MALLEY = OMALLEY, MT = MOUNT, ST JOHN'S = SAINT JOHNS,
    MC KINLEY = MCKINLEY."""
    words = re.sub(r"[^A-Z0-9 ]", "", str(name or "").upper()).split()
    swap = {"MT": "MOUNT", "ST": "SAINT", "FT": "FORT"}
    if words:
        words[0] = swap.get(words[0], words[0])
    return "".join(words)


@dataclass
class Reading:
    """One way to read the street part: direction, name, type."""

    name: str
    direction: str = ""
    street_type: str = ""


@dataclass
class ParsedAddress:
    raw: str
    house_number: Optional[int] = None
    unit: str = ""
    # Most literal reading first.
    readings: List[Reading] = field(default_factory=list)
    problem: str = ""

    @property
    def names(self) -> List[str]:
        return list(dict.fromkeys(r.name for r in self.readings))


def parse_address(raw: Any) -> ParsedAddress:
    text = " ".join(str(raw or "").upper().split())
    parsed = ParsedAddress(raw=str(raw or "").strip())
    if not text:
        parsed.problem = "empty"
        return parsed

    segments = [s.strip() for s in text.split(",") if s.strip()]
    tokens = re.sub(r"[.]", "", segments[0]).split()
    # "... Ave, Ste 150, Anchorage": a later segment may be the unit.
    # "Apt #5" and "Ste. 150" are units too: the id is the first word
    # after the unit word that is not the "#" itself.
    for seg in segments[1:]:
        words = seg.replace(".", "").replace("#", " # ").split()
        if words and (words[0] in UNIT_WORDS or words[0] == "#"):
            ids = [w for w in words[1:] if w != "#"]
            if ids:
                parsed.unit = ids[0]

    if not tokens or not re.fullmatch(r"\d{1,6}", tokens[0]):
        parsed.problem = "no_house_number"
        return parsed
    parsed.house_number = int(tokens[0])
    tokens = tokens[1:]
    if tokens and tokens[0] == "1/2":
        tokens = tokens[1:]

    # Trailing ZIP / state / city when no commas separated them.
    if tokens and re.fullmatch(r"\d{5}(-\d{4})?", tokens[-1]):
        tokens = tokens[:-1]
    if tokens and tokens[-1] in ("AK", "ALASKA"):
        tokens = tokens[:-1]
    for city in CITIES:
        n = len(city)
        if len(tokens) > n and tuple(tokens[-n:]) == city:
            # "17041 EAGLE RIVER RD" does not end in the city, and
            # "100 EAGLE RIVER" keeps it: something must be left.
            tokens = tokens[:-n]
            break

    # A unit written inline: "... AVE STE 150", "... AVE #150".
    for i, tok in enumerate(tokens):
        if i == 0:
            continue
        if tok.startswith("#") and len(tok) > 1:
            parsed.unit = parsed.unit or tok[1:]
            tokens = tokens[:i]
            break
        if (tok in UNIT_WORDS or tok == "#") and i + 1 < len(tokens):
            # "SPACE" and "LOT" are unit words only before an id that
            # ends the address; "1200 PARKING LOT RD" is not a unit.
            if i + 2 == len(tokens):
                parsed.unit = parsed.unit or tokens[i + 1].lstrip("#")
                tokens = tokens[:i]
                break
    if not tokens:
        parsed.problem = "no_street"
        return parsed

    def name_of(words: List[str]) -> str:
        out = []
        for w in words:
            m = _ORDINAL_RE.match(w)
            out.append(_ordinal(int(m.group(1))) if m else w)
        return " ".join(out)

    readings: List[Reading] = []

    def add(direction: str, words: List[str], street_type: str) -> None:
        if not words:
            return
        r = Reading(name_of(words), direction, street_type)
        if r not in readings:
            readings.append(r)

    lead = DIRECTIONS.get(tokens[0]) if len(tokens) > 1 else None
    tail = STREET_TYPES.get(tokens[-1]) if len(tokens) > 1 else None
    if lead and tail:
        add(lead, tokens[1:-1], tail)
    if tail:
        add("", tokens[:-1], tail)
    if lead:
        add(lead, tokens[1:], "")
    add("", tokens, "")
    parsed.readings = readings
    if not readings:
        parsed.problem = "no_street"
    return parsed


def like_pattern(name: Any) -> Optional[str]:
    """A LIKE pattern that finds a street name however it is
    punctuated or spaced (OMALLEY -> O%M%A%L%L%E%Y finds O'MALLEY), or
    None for a name too short to search this way. Letters and digits
    only, so it is safe inside a quoted SQL literal."""
    letters = loose(name)
    if len(letters) < 4:
        return None
    return "%".join(letters)


def _blank(value: Any) -> bool:
    return value is None or str(value).strip() == ""


def _street_key(row: Dict[str, Any]) -> Tuple[str, str, str, str]:
    return (
        str(row.get("PREFIX_DIRECTIONAL") or "").strip(),
        str(row.get("STREET_NAME") or "").strip(),
        str(row.get("STREET_TYPE") or "").strip(),
        str(row.get("SUFFIX_DIRECTIONAL") or "").strip(),
    )


def street_label(key: Iterable[str], house_number: Any = None) -> str:
    parts = [str(house_number)] if house_number is not None else []
    parts += [p for p in key if p]
    return " ".join(parts)


def _fits(reading: Reading, key: Tuple[str, str, str, str]) -> bool:
    """Does a street carry everything this reading states?"""
    direction, name, street_type, _ = key
    if name != reading.name:
        return False
    if reading.direction and direction != reading.direction:
        return False
    if reading.street_type and street_type != reading.street_type:
        return False
    return True


def _contradicts(reading: Reading, key: Tuple[str, str, str, str]) -> bool:
    """Does the street's stored direction or type differ from one the
    reading states? A part either side leaves blank contradicts nothing."""
    direction, _, street_type, _ = key
    return bool(
        (reading.direction and direction and direction != reading.direction)
        or (
            reading.street_type
            and street_type
            and street_type != reading.street_type
        )
    )


@dataclass
class Match:
    status: str  # matched | ambiguous | not_found
    row: Optional[Dict[str, Any]] = None
    unit_count: int = 0
    notes: List[str] = field(default_factory=list)
    candidates: List[str] = field(default_factory=list)


def match_rows(
    parsed: ParsedAddress, rows: List[Dict[str, Any]], is_loose: bool = False
) -> Match:
    """Pick the address point for ``parsed`` from rows that share its
    house number. ``is_loose`` compares street names by ``loose``."""
    number = parsed.house_number
    rows = [r for r in rows if r.get("HOUSE_NUMBER") == number]
    streets: Dict[Tuple[str, str, str, str], List[Dict[str, Any]]] = {}
    for r in rows:
        streets.setdefault(_street_key(r), []).append(r)

    chosen: List[Tuple[str, str, str, str]] = []
    if is_loose:
        # Spelling may differ; a direction or street type may not. 632
        # E 6TH AVE is not 632 W 6TH AVE (another council), and BIRCH ST
        # is not BIRCH RD, so a street whose stored direction or type
        # contradicts what was written is offered, never matched.
        refused: List[Tuple[str, str, str, str]] = []
        for k in streets:
            same_name = [
                r for r in parsed.readings if loose(r.name) == loose(k[1])
            ]
            if not same_name:
                continue
            if any(not _contradicts(r, k) for r in same_name):
                chosen.append(k)
            else:
                refused.append(k)
        if not chosen and refused:
            return Match(
                "not_found",
                candidates=sorted(street_label(k, number) for k in refused),
                notes=[
                    "A street of that name has this number, but with a "
                    "different direction or street type from the one "
                    "given; it is in candidates. Repeat with the "
                    "candidate if it is the address meant."
                ],
            )
    else:
        # The first reading any street satisfies wins: readings run from
        # the most specific (direction + name + type) to the bare words.
        for reading in parsed.readings:
            chosen = [k for k in streets if _fits(reading, k)]
            if chosen:
                break
    if not chosen:
        return Match("not_found")

    notes: List[str] = []
    if len(chosen) > 1:
        # 300 E 5TH AVE and 300 W 5TH AVE are different places. What the
        # caller wrote may still settle it.
        best = parsed.readings[0] if parsed.readings else None
        narrowed = [
            k
            for k in chosen
            if best
            and (not best.direction or k[0] == best.direction)
            and (not best.street_type or k[2] == best.street_type)
        ]
        pool = narrowed or chosen
        # Written with no direction, and one of the streets is stored
        # with none: that is the address as written. 216 BUNN ST and
        # 216 N BUNN ST are two parcels in Mountain View, and "216
        # Bunn St" used to come back as ambiguous between them.
        literal = (
            [k for k in pool if not k[0]]
            if best and not best.direction
            else []
        )
        if len(narrowed) == 1:
            chosen = narrowed
        elif len(literal) == 1:
            others = sorted(
                street_label(k, number) for k in pool if k != literal[0]
            )
            chosen = literal
            notes.append(
                "Matched as written, with no direction. Also on file "
                "with a direction, a different address: "
                + "; ".join(others)
                + ". Repeat with the direction if that one is meant."
            )
        else:
            return Match(
                "ambiguous",
                candidates=sorted(street_label(k, number) for k in chosen),
                notes=[
                    "More than one street has this number. Repeat with "
                    "the direction (E/W/N/S) and street type (AVE/ST/...)."
                ],
            )

    key = chosen[0]
    group = streets[key]
    # Active before temporary, then the building itself before a unit.
    group.sort(
        key=lambda r: (
            r.get("STATUS") != "A",
            not _blank(r.get("UNIT_ID")),
            str(r.get("UNIT_ID") or ""),
        )
    )
    units = [r for r in group if not _blank(r.get("UNIT_ID"))]
    row = group[0]
    if parsed.unit:
        want = parsed.unit.upper()
        exact = [
            r for r in units if str(r.get("UNIT_ID")).strip().upper() == want
        ]
        if exact:
            row = exact[0]
        else:
            notes.append(
                f"Unit {parsed.unit} is not an address point here "
                f"({len(units)} unit record(s) exist); "
                + (
                    "the building's own point is given."
                    if _blank(row.get("UNIT_ID"))
                    else "another unit's point is given."
                )
            )
    elif units and not _blank(row.get("UNIT_ID")):
        notes.append(
            f"Every address point here is a unit ({len(units)}); the "
            f"first is given. Units of one building share its districts."
        )
    best = parsed.readings[0] if parsed.readings else None
    if best and best.direction and key[0] and key[0] != best.direction:
        notes.append(f"Stored direction is {key[0]}, not {best.direction}.")
    if best and best.street_type and key[2] and key[2] != best.street_type:
        notes.append(f"Stored street type is {key[2]}, not {best.street_type}.")
    # The reading that matched (not readings[0]: "300 North Star St"
    # matches as NORTH STAR, not as N STAR).
    used = next(
        (
            r
            for r in parsed.readings
            if (
                loose(r.name) == loose(key[1]) and not _contradicts(r, key)
                if is_loose
                else _fits(r, key)
            )
        ),
        None,
    )
    if used and used.direction and not key[0]:
        # "312 N Lane St" is 312 LANE ST: the layer has no N Lane St.
        # Say so -- in Mountain View N BUNN ST and BUNN ST are
        # different blocks.
        notes.append(
            f"The address on file has no direction: the {used.direction} "
            f"written is not part of it. Check that "
            f"{street_label(key, number)} is the place meant."
        )
    if is_loose and key[1] not in {r.name for r in parsed.readings}:
        notes.append(f"Matched on spelling: stored as {key[1]}.")
    return Match("matched", row=row, unit_count=len(units), notes=notes)


def close_streets(
    parsed: ParsedAddress, rows: List[Dict[str, Any]], limit: int = 4
) -> List[str]:
    """Streets with this house number whose names resemble the one
    asked for (a typo, a missing word)."""
    number = parsed.house_number
    by_loose: Dict[str, Tuple[str, str, str, str]] = {}
    for r in rows:
        if r.get("HOUSE_NUMBER") == number:
            by_loose.setdefault(loose(_street_key(r)[1]), _street_key(r))
    # Also without the last word: "632 W 6TH STRET" is 6TH with a
    # misspelt street type. Offered as a candidate, never matched: the
    # same rule would turn "200 EAGLE GLACIER" into 200 EAGLE ST.
    wanted = list(parsed.names)
    for n in parsed.names:
        if " " not in n:
            continue
        rest, dropped = n.rsplit(" ", 1)
        # "1300 E 15TH" less its last word is "E", and E ST is a street:
        # the direction the caller wrote, offered as the street. A bare
        # letter is kept only when the word dropped reads as a street
        # type ("1300 E STRET" is 1300 E ST).
        if rest in DIRECTIONS and not difflib.get_close_matches(
            dropped, list(STREET_TYPES), n=1, cutoff=0.7
        ):
            continue
        wanted.append(rest)
    asked_ordinals = {
        loose(n) for n in parsed.names if _ORDINAL_RE.match(loose(n))
    }
    out: List[str] = []
    for name in dict.fromkeys(wanted):
        hits = [loose(name)] if loose(name) in by_loose else []
        hits += difflib.get_close_matches(
            loose(name), list(by_loose), n=limit, cutoff=0.75
        )
        for hit in hits:
            # 36TH is not a misspelling of 6TH or 136TH: another
            # numbered street is another street, often miles away.
            if (
                asked_ordinals
                and _ORDINAL_RE.match(hit)
                and hit not in asked_ordinals
            ):
                continue
            label = street_label(by_loose[hit], number)
            if label not in out:
                out.append(label)
    return out[:limit]


def nearest_numbers(
    parsed: ParsedAddress, rows: List[Dict[str, Any]], limit: int = 4
) -> List[str]:
    """The house numbers nearest the one asked for, on the same street."""
    number = parsed.house_number or 0
    seen: Dict[Tuple[int, Tuple[str, str, str, str]], None] = {}

    def fits_loosely(reading: Reading, key: Tuple[str, str, str, str]) -> bool:
        return _fits(
            Reading(loose(reading.name), reading.direction, reading.street_type),
            (key[0], loose(key[1]), key[2], key[3]),
        )

    for r in rows:
        n = r.get("HOUSE_NUMBER")
        if isinstance(n, int) and any(
            fits_loosely(reading, _street_key(r))
            for reading in parsed.readings
        ):
            seen.setdefault((n, _street_key(r)), None)
    ranked = sorted(seen, key=lambda item: (abs(item[0] - number), item[0]))
    return [street_label(key, n) for n, key in ranked[:limit]]


def point_on_range(
    paths: Any, first: Any, last: Any, number: int
) -> Optional[Tuple[float, float]]:
    """Where ``number`` falls along a street segment whose address
    range runs from ``first`` (start of the line) to ``last`` (end).

    ``paths`` is the segment's Esri polyline in lon/lat. Returns
    (lon, lat), or None when the range does not hold the number or the
    line cannot be read. A range may run downwards (first > last).
    """
    if not isinstance(first, (int, float)) or not isinstance(
        last, (int, float)
    ):
        return None
    if isinstance(first, bool) or isinstance(last, bool):
        return None
    if not min(first, last) <= number <= max(first, last):
        return None
    points: List[Tuple[float, float]] = []
    # The pieces of the line, part by part: a line in several parts has
    # gaps between them, and no number belongs in a gap.
    pieces: List[Tuple[Tuple[float, float], Tuple[float, float]]] = []
    for path in paths or []:
        part: List[Tuple[float, float]] = []
        for pos in path or []:
            try:
                part.append((float(pos[0]), float(pos[1])))
            except (TypeError, ValueError, IndexError):
                return None
        points.extend(part)
        pieces.extend(zip(part, part[1:]))
    if not points:
        return None
    if not pieces or first == last:
        return points[len(points) // 2] if first == last else points[0]
    share = (number - first) / (last - first)
    # Lengths on a local grid: a degree of longitude is shorter than a
    # degree of latitude by cos(latitude).
    squeeze = math.cos(math.radians(points[0][1]))
    lengths = [
        math.hypot((b[0] - a[0]) * squeeze, b[1] - a[1]) for a, b in pieces
    ]
    total = sum(lengths)
    if total == 0:
        return points[0]
    target = share * total
    for index, ((a, b), length) in enumerate(zip(pieces, lengths)):
        if target <= length or index == len(pieces) - 1:
            t = 0.0 if length == 0 else min(max(target / length, 0.0), 1.0)
            return (a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t)
        target -= length
    return points[-1]
