"""Reading "Huffman Rd & Old Seward Hwy" against MOA's street
intersections (Streets_Intersections_Hosted).

The layer has one point per intersection with up to four street labels,
Street1..Street4, written as people write them ("E 6th Ave", "Mc Phee
Ave", "Glenn SB on Bragaw"); a label may be null with a later one set.
Everything here is pure: text in, matches out. The plugin queries.

Built from the logs of 2026-12-15..17: Claude.ai sessions located
intersections with hand-written ``UPPER(Street1) LIKE '%HUFFMAN R%'``
clauses, and found the cross streets of some thirty addresses with one
spatial_query_point call each.
"""

import difflib
import math
import re
from dataclasses import replace
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .addresses import Reading, loose, parse_address

STREET_FIELDS = ("Street1", "Street2", "Street3", "Street4")

# "A & B", "A and B", "A / B", "A @ B", "A at B". No \s* around it:
# the parts are stripped anyway, and a leading \s* made a long run of
# spaces cost its length squared (10,000 spaces: 1.3 s).
_SEPARATOR_RE = re.compile(r"&|/|@|\+|\band\b|\bat\b", re.I)

# Points of one intersection (a divided road, its ramps) lie within
# this many metres of each other; farther apart is another crossing.
CLUSTER_M = 150.0


def split_intersection(text: Any) -> Optional[Tuple[str, str]]:
    """The two street names of an intersection, or None when the text
    does not name exactly two. A city or ZIP after a comma is dropped."""
    first = str(text or "").split(",")[0].strip()
    parts = [p.strip() for p in _SEPARATOR_RE.split(first) if p.strip()]
    if len(parts) != 2:
        return None
    return parts[0], parts[1]


# Names people use that the layer files under another ("New Seward
# Hwy" is "Seward Hwy" on every intersection point).
STREET_ALIASES = {"NEW SEWARD": "SEWARD"}

# loose_label_clause: a word this long or longer is also tried with a
# space after each of its first SPLIT_MAX letters.
SPLIT_MIN_WORD = 5
SPLIT_MAX = 4


def street_readings(name: str) -> List[Reading]:
    """Every way to read a street name (direction, name, type), the
    same way find_address reads the street part of an address, plus
    the name the layer uses when the one written is in STREET_ALIASES."""
    readings = list(parse_address("1 " + name).readings)
    for r in list(readings):
        alias = STREET_ALIASES.get(r.name)
        if alias:
            other = replace(r, name=alias)
            if other not in readings:
                readings.append(other)
    return readings


def without_direction(readings: Iterable[Reading]) -> List[Reading]:
    """The same readings with no direction, so that "W Dimond Blvd"
    also fits "E Dimond Blvd". Unchanged when none has one."""
    out: List[Reading] = []
    for r in readings:
        bare = replace(r, direction="") if r.direction else r
        if bare not in out:
            out.append(bare)
    return out


def search_names(readings: Iterable[Reading]) -> List[str]:
    """The bare names to search the labels for, shortest first
    ("OLD SEWARD" before "OLD SEWARD HWY")."""
    names = {r.name for r in readings}
    return sorted(names, key=lambda n: (len(n), n))


def label_clause(name: str) -> str:
    """A WHERE clause matching any of the four labels that contains the
    words of ``name`` in order, whatever lies between them ("LAKE
    OTIS" finds "Lake Otis Pkwy", "O'MALLEY" finds "O'Malley Rd").
    Letters, digits and % only, so safe inside a quoted literal.

    Not letter by letter, as find_address's spelling search is: that
    pattern made the layer refuse several such queries at once with
    "Unable to perform query" (2026-12-16)."""
    words = re.findall(r"[A-Z0-9]+", name.upper())
    pattern = "%".join(words)
    return "(" + " OR ".join(
        f"UPPER({f}) LIKE '%{pattern}%'" for f in STREET_FIELDS
    ) + ")"


def loose_label_clause(name: str) -> str:
    """label_clause, also matching a label that has a space or an
    apostrophe inside a word written as one: "DEARMOUN" finds "De
    Armoun Rd", "MCPHEE" "Mc Phee Ave", "OMALLEY" "O'Malley Rd",
    "LAKEOTIS" "Lake Otis Pkwy" (log review 2026-12-29). The layer
    cannot strip spaces itself, so each long word is tried split after
    its first one to SPLIT_MAX letters. It matches more than is meant;
    the labels it returns are judged by label_match."""
    words = re.findall(r"[A-Z0-9]+", name.upper())
    patterns = ["%".join(words)]
    for i, w in enumerate(words):
        if len(w) < SPLIT_MIN_WORD or not w.isalpha():
            continue
        for k in range(1, min(SPLIT_MAX, len(w) - 2) + 1):
            split = words[:i] + [w[:k] + "%" + w[k:]] + words[i + 1 :]
            patterns.append("%".join(split))
    return "(" + " OR ".join(
        f"UPPER({f}) LIKE '%{p}%'" for p in patterns for f in STREET_FIELDS
    ) + ")"


def labels_for(
    asked: List[Reading], features: List[Dict[str, Any]]
) -> List[str]:
    """The stored labels among ``features`` that are the street asked
    for; when none is, those whose name holds it. Sorted."""
    fits: Dict[str, int] = {}
    for f in features:
        for lab in _labels(f.get("attributes") or {}):
            if lab not in fits:
                fits[lab] = label_match(asked, lab)
    for level in (2, 1):
        hit = sorted(lab for lab, fit in fits.items() if fit == level)
        if hit:
            return hit
    return []


def in_labels_clause(labels: Iterable[str]) -> str:
    """A WHERE clause: one of the four street fields is one of these
    stored labels, exactly."""
    quoted = ",".join("'" + lab.replace("'", "''") + "'" for lab in labels)
    return "(" + " OR ".join(
        f"{f} IN ({quoted})" for f in STREET_FIELDS
    ) + ")"


def close_labels(
    name: str, features: List[Dict[str, Any]], limit: int = 4
) -> List[str]:
    """Stored labels spelled nearly like ``name`` ("Bentzen" ->
    "Benson"), nearest first, for a name no label matches."""
    target = loose(name)
    by_loose: Dict[str, str] = {}
    for f in features:
        for lab in _labels(f.get("attributes") or {}):
            for r in street_readings(lab)[:1]:
                by_loose.setdefault(loose(r.name), lab)
    near = difflib.get_close_matches(
        target, list(by_loose), n=limit, cutoff=0.7
    )
    return [by_loose[n] for n in near]


def _compatible(asked: Reading, stored: Reading) -> bool:
    """Same street, allowing a direction or type either side left out."""
    if asked.direction and stored.direction and (
        asked.direction != stored.direction
    ):
        return False
    if asked.street_type and stored.street_type and (
        asked.street_type != stored.street_type
    ):
        return False
    return True


def label_match(asked: List[Reading], label: str) -> int:
    """How well a stored label fits the street asked for: 2 the same
    street, 1 a name that holds the one asked for as whole words ("New
    Seward Hwy" for "Seward Hwy"), 0 not that street."""
    stored = street_readings(label)
    if not stored:
        return 0
    best = 0
    for a in asked:
        if any(
            _compatible(a, s) and loose(s.name) == loose(a.name)
            for s in stored
        ):
            return 2
        # A name that holds the one asked for is judged on the label as
        # most literally read, its direction and type taken apart:
        # otherwise "W 6th Ave" would hold "6TH" (asked: E 6th Ave) and
        # "Tudor Ct" would hold "TUDOR" (asked: Tudor Rd).
        literal = stored[0]
        words, have = a.name.split(), literal.name.split()
        n = len(words)
        if (
            n
            and _compatible(a, literal)
            and any(
                have[i : i + n] == words for i in range(len(have) - n + 1)
            )
        ):
            best = 1
    return best


def _labels(attributes: Dict[str, Any]) -> List[str]:
    out: List[str] = []
    for f in STREET_FIELDS:
        value = str(attributes.get(f) or "").strip()
        if value and value not in out:
            out.append(value)
    return out


def metres_between(a: Tuple[float, float], b: Tuple[float, float]) -> float:
    """Distance between two lon/lat points, on a local flat grid (fine
    at the scale of a city)."""
    mid = math.radians((a[1] + b[1]) / 2)
    dx = (b[0] - a[0]) * math.cos(mid) * 111_320.0
    dy = (b[1] - a[1]) * 110_574.0
    return math.hypot(dx, dy)


def match_intersections(
    first: List[Reading],
    second: List[Reading],
    features: List[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], bool]:
    """The places where the two streets meet, from intersection
    features (Esri JSON, points in lon/lat).

    A feature counts when one of its labels is the first street and
    another is the second. Labels that ARE the street asked for win;
    only when no feature has both does a label that holds the name
    ("New Seward Hwy" for "Seward Hwy") count, and the second value
    returned is then True. Points within CLUSTER_M of each other are
    one place. Each place: {lon, lat, streets, community_council,
    intersection_ids}."""
    scored = []
    for f in features:
        attributes = f.get("attributes") or {}
        geometry = f.get("geometry") or {}
        x, y = geometry.get("x"), geometry.get("y")
        if not isinstance(x, (int, float)) or not isinstance(y, (int, float)):
            continue
        labels = _labels(attributes)
        fit_a = {lab: label_match(first, lab) for lab in labels}
        fit_b = {lab: label_match(second, lab) for lab in labels}
        best = 0
        for la, sa in fit_a.items():
            for lb, sb in fit_b.items():
                if la != lb and sa and sb:
                    best = max(best, min(sa, sb))
        if best:
            scored.append((best, (float(x), float(y)), attributes, labels))
    if not scored:
        return [], False
    top = max(s[0] for s in scored)
    kept = [s for s in scored if s[0] == top]

    clusters: List[List[Tuple[Any, ...]]] = []
    for item in kept:
        home = None
        for c in clusters:
            if any(metres_between(item[1], o[1]) <= CLUSTER_M for o in c):
                home = c
                break
        if home is None:
            clusters.append([item])
        else:
            home.append(item)

    places: List[Dict[str, Any]] = []
    for c in clusters:
        lon = sum(i[1][0] for i in c) / len(c)
        lat = sum(i[1][1] for i in c) / len(c)
        streets: List[str] = []
        ids: List[Any] = []
        councils: List[str] = []
        for _, _, attributes, labels in c:
            for lab in labels:
                if lab not in streets:
                    streets.append(lab)
            if attributes.get("IntersectionID") is not None:
                ids.append(attributes.get("IntersectionID"))
            council = attributes.get("Community_Council")
            if council and council not in councils:
                councils.append(council)
        places.append(
            {
                "lon": round(lon, 6),
                "lat": round(lat, 6),
                "streets": streets,
                "community_council": "; ".join(councils) or None,
                "intersection_ids": ids,
            }
        )
    places.sort(key=lambda p: (p["community_council"] or "", p["lat"]))
    return places, top == 1


def nearest_intersections(
    point: Tuple[float, float],
    features: List[Dict[str, Any]],
    within_m: float,
    limit: int = 2,
) -> List[Dict[str, Any]]:
    """The intersections nearest a point, nearest first:
    {streets, distance_m, lon, lat}."""
    found = []
    for f in features:
        geometry = f.get("geometry") or {}
        x, y = geometry.get("x"), geometry.get("y")
        if not isinstance(x, (int, float)) or not isinstance(y, (int, float)):
            continue
        # "Unnamed Rd" is a driveway or service road: no use as a
        # cross street, so a point needs two named streets.
        labels = [
            lab
            for lab in _labels(f.get("attributes") or {})
            if not lab.upper().startswith("UNNAMED")
        ]
        if len(labels) < 2:
            continue
        d = metres_between(point, (float(x), float(y)))
        if d <= within_m:
            found.append((d, labels, float(x), float(y)))
    found.sort(key=lambda t: t[0])
    out: List[Dict[str, Any]] = []
    for d, labels, x, y in found:
        if any(o["streets"] == labels for o in out):
            continue
        out.append(
            {
                "streets": labels,
                "distance_m": round(d),
                "lon": round(x, 6),
                "lat": round(y, 6),
            }
        )
        if len(out) >= limit:
            break
    return out
