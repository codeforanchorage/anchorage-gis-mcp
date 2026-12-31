"""Anchorage GIS plugin for OpenContext.

Access to the Municipality of Anchorage GIS Gallery and spatial data via
the ArcGIS Portal REST API. Everything a GIS deployment shares --
discovery, schema, attribute and spatial queries, the polygon analytics,
upstream resilience, structured output -- lives in the
`opencontext-arcgis-hub` package (`arcgis_hub.plugin.ArcGISHubPlugin`).
This module holds only what is specific to Anchorage: MOA wording, the
municipal bounding box, the assessor-layer banner, the two parcel
tools (`find_parcel`, `footprint_for_parcel`), and the address lookup
(`find_address`; its parser is in `addresses.py`).

To change shared behaviour, change it in opencontext-arcgis-hub, tag a
release, and move the pin in requirements.txt / pyproject.toml.
"""

import asyncio
import json
import logging
import re
from typing import Any, Dict, List, Optional, Tuple

import pyclipper

from arcgis_hub.plugin import (  # noqa: F401  (re-exported for tests)
    RETRY_MIN_REMAINING_S,
    TOOL_CALL_BUDGET_S,
    ArcGISHubPlugin,
    UpstreamTimeoutError,
    _call_deadline,
)
from arcgis_hub.where_validator import OutFieldsValidator, WhereValidator
from core.interfaces import ToolDefinition, ToolInputError
from plugins.anchorage_gis.addresses import (
    point_on_range,
    close_streets,
    like_pattern,
    match_rows,
    nearest_numbers,
    parse_address,
    ParsedAddress,
)
from plugins.anchorage_gis.config_schema import AnchorageGISPluginConfig
from plugins.anchorage_gis.intersections import (
    CLUSTER_M as CLUSTER_NOTE_M,
    STREET_FIELDS,
    close_labels,
    in_labels_clause,
    label_clause,
    labels_for,
    loose_label_clause,
    match_intersections,
    nearest_intersections,
    search_names,
    split_intersection,
    street_readings,
    without_direction,
)

logger = logging.getLogger(__name__)


def _replace_text(node: Any, old: str, new: str) -> Any:
    """Deep copy of a JSON-schema tree with `old` replaced in strings."""
    if isinstance(node, dict):
        return {k: _replace_text(v, old, new) for k, v in node.items()}
    if isinstance(node, list):
        return [_replace_text(v, old, new) for v in node]
    if isinstance(node, str):
        return node.replace(old, new)
    return node


class AnchorageGISPlugin(ArcGISHubPlugin):
    """Plugin for accessing Municipality of Anchorage GIS data."""

    plugin_name = "anchorage_gis"
    plugin_version = "1.12.2"

    CONFIG_CLASS = AnchorageGISPluginConfig
    DISPLAY_NAME = "Anchorage GIS"
    REGION_NAME = "Anchorage"

    # On-prem MOA hosts we'll proxy without further checks.
    ONPREM_HOST_SUFFIXES = (".muni.org",)

    TEXT = {
        **ArcGISHubPlugin.TEXT,
        "ambiguity_warning": (
            "\n> **AMBIGUITY WARNING:** multiple queryable "
            "layers match this topic. They may be maintained "
            "by different agencies (e.g. municipal vs state "
            "vs federal) or cover different subsets (e.g. "
            "all trails vs nordic trails only). For 'how "
            "many?' / 'list all' questions, do NOT silently "
            "pick the first one -- either (a) query each "
            "layer with `limit=1` and report a breakdown of "
            "totals, or (b) ask the user which subset they "
            "mean (e.g. 'municipal Parks & Rec', 'state-"
            "managed', 'all combined'). The titles below "
            "hint at scope (look for agency prefixes like "
            "'ADNR', 'USFS', 'ParksRec', 'NSAA').\n\n"
        ),
        "unmatched_diagnosis": (
            "This usually indicates data-quality signal "
            "(stray coordinates, records outside the city "
            "boundary)."
        ),
        "mercator_inflation": "~4.3x at Anchorage",
        "coverage_verify_hint": (
            "Verify individual parcels with "
            "footprint_for_parcel, which clips buildings "
            "to the lot line."
        ),
        "stacked_records_note": (
            "MOA layers hold multipart parcels plus stacked "
            "Lease records. On PropertyInformation_Hosted add "
            "GIS_Category IN ('Parcel','Economic') to "
            "target_where to drop the stacked records "
            "('Economic' rows are land with no 'Parcel' row, "
            "so GIS_Category='Parcel' alone leaves them out)."
        ),
        "spanning_example": (
            "should be a parcels layer (e.g. MOA_Parcels_Hosted, "
            "TaxParcels_Hosted) and classification should be a "
            "zoning layer (e.g. Zoning_Hosted). Use "
        ),
        "parcel_layer_examples": (
            "(e.g. "
            "MOA_Parcels_Hosted, TaxParcels_Hosted, "
            "PropertyInformation_Hosted) "
        ),
        "shape_area_note": (
            "NOTE: Shape__Area on MOA hosted layers is "
            "WEB MERCATOR, not a real area -- it is "
            "inflated ~4.3x at Anchorage's latitude. The "
        ),
        "hosted_layers": "MOA hosted layers",
    }

    # ── Coverage of the municipality ─────────────────────────────────────

    # Anchorage muni bbox in WGS84 (xmin, ymin, xmax, ymax) -- used for
    # the coverage-gap devil's-advocate check, not for filtering. Exact
    # boundary fidelity isn't needed; the goal is to flag clearly
    # partial-coverage layers (e.g. a single neighborhood layer).
    #
    # Sized to the municipality-wide parcel layer
    # (PropertyInformation_Hosted: -150.288..-148.802, 60.768..61.486,
    # measured 2026-11-18) plus a small margin. The earlier, looser box
    # (-150.5, 60.5, -148.5, 61.6) was 2.2x that area, so the parcel
    # layer itself scored 48% and every query on it carried a false
    # LIMITED COVERAGE warning.
    ANCHORAGE_BBOX_WGS84 = (-150.3, 60.75, -148.8, 61.5)
    @classmethod
    def _anchorage_coverage_pct(cls, extent: Any) -> Optional[float]:
        # Returns (layer intersect muni) / muni-area, in [0, ~1+]. >1 if the
        # layer is larger than the muni (statewide data). Used to fire
        # the LIMITED COVERAGE caveat for layers covering <50% of the
        # muni. Returns None when we can't honestly compute coverage
        # (unhandled SR, malformed extent) so the caveat is suppressed
        # rather than guessed.
        if not isinstance(extent, dict):
            return None
        coords = [extent.get(k) for k in ("xmin", "ymin", "xmax", "ymax")]
        if any(not isinstance(v, (int, float)) for v in coords):
            return None
        xmin, ymin, xmax, ymax = coords
        # Degenerate bbox (single point or zero-width/height) carries no
        # useful coverage signal -- a hospital layer with one point in
        # downtown isn't "non-overlapping Anchorage", it just has no
        # area. Return None so the caveat stays silent.
        if xmin == xmax or ymin == ymax:
            return None
        sr = extent.get("spatialReference") or {}
        wkid = sr.get("wkid") or sr.get("latestWkid")
        if wkid in (4326, 4269):
            pass
        elif wkid in (102100, 3857, 102113):
            xmin, ymin = cls._webmerc_to_wgs84(xmin, ymin)
            xmax, ymax = cls._webmerc_to_wgs84(xmax, ymax)
        else:
            return None
        muni = cls.ANCHORAGE_BBOX_WGS84
        ix = max(xmin, muni[0])
        iy = max(ymin, muni[1])
        ax = min(xmax, muni[2])
        ay = min(ymax, muni[3])
        if ix >= ax or iy >= ay:
            return 0.0
        intersection = (ax - ix) * (ay - iy)
        muni_area = (muni[2] - muni[0]) * (muni[3] - muni[1])
        return intersection / muni_area
    @classmethod
    def _region_coverage_pct(cls, extent: Any) -> Optional[float]:
        return cls._anchorage_coverage_pct(extent)

    # ── Assessor layer banner ────────────────────────────────────────────

    # Layer-specific traps surfaced as a response banner. These are
    # properties of the published assessment roll, not of this server, and
    # they have each already produced a wrong public-facing number. They
    # live here rather than only in the tool description so they reach the
    # caller at the moment they query the layer.
    PROPERTY_INFO_ITEM_ID = "57d6ff611f444d75a1bf2b4a1d340163"

    ASSESSOR_TRAP_BANNER = (
        "**ASSESSOR DATA TRAPS (PropertyInformation_Hosted):**\n"
        "- `Total_Living_Units` CANNOT be summed naively. Condo parcels "
        "each repeat their whole building's unit total, and "
        "`Land_Use='Lease Master'` rows duplicate apartment entries. "
        "Count condo parcels as one unit each, and sum "
        "`Total_Living_Units` only for `Land_Use NOT LIKE 'Condo%' AND "
        "Land_Use <> 'Lease Master'`.\n"
        "- `Property_Type='Residential'` UNDERCOUNTS dwellings: apartment "
        "buildings are classified `Commercial` in the assessment roll.\n"
        "- `Total_Living_Units` has miscoded outliers -- a mini-warehouse "
        "at 10880 Mausel St carries 423 'living units' (storage units), a "
        "single-family parcel at 20490 Icefall Dr carries 101. "
        "Cross-validate against `Land_Use` for any unit-count work.\n"
        "- `Zoning_District` is NOT normalized: both `B-2C` and `B2C` "
        "exist as distinct values (likewise other B-2 districts), so a "
        "WHERE clause on one form silently misses the other. Call "
        "`get_distinct_values(field='Zoning_District', like='B2')` before "
        "filtering.\n"
        "- ~1,070 records have an EMPTY `Parcel_ID` (the empty string "
        "'', not NULL) and a null `Land_Use`, `Legal_Description` and "
        "`Appraised_Total_Value`. They carry geometry but nothing else "
        "and inflate every count by ~1%. Add `Parcel_ID <> ''` when "
        "counting; `Parcel_ID IS NOT NULL` removes none of them.\n"
        "- Rows are POLYGONS, not parcels. A parcel in several pieces is "
        "several rows, and `Lease` rows (~600) are stacked on the land "
        "they occupy. Land is `GIS_Category` 'Parcel' (~98,400 rows) OR "
        "'Economic' (~780 rows): an Economic row is land that has NO "
        "'Parcel' row (Anchorage City Hall and about 300 single-family "
        "homes are recorded this way), so `GIS_Category='Parcel'` alone "
        "silently drops those properties. Use `GIS_Category IN "
        "('Parcel','Economic')` to leave out the stacked leases."
    )

    # On a result of a few records (one parcel looked up, a point
    # lookup) the six traps above are about counting and summing, which
    # the caller is not doing; the full list was ~1,900 characters in
    # front of every such answer.
    ASSESSOR_TRAP_BRIEF = (
        "**Assessor data note (PropertyInformation_Hosted):** counts "
        "and sums on this layer have known traps (living-unit totals, "
        "apartments classed Commercial, two spellings of some zoning "
        "districts, ~1,070 rows with an empty Parcel_ID, lease rows "
        "stacked on land). They are listed in full with any result of "
        "more than 5 matching records, e.g. `query_data(item_id, "
        "limit=1)`: read them before counting or totalling."
    )

    def _query_result_banner(self, item_id: str) -> Optional[str]:
        if item_id == self.PROPERTY_INFO_ITEM_ID:
            return self.ASSESSOR_TRAP_BANNER
        return None

    def _query_result_banner_brief(self, item_id: str) -> Optional[str]:
        if item_id == self.PROPERTY_INFO_ITEM_ID:
            return self.ASSESSOR_TRAP_BRIEF
        return None

    # Words Anchorage users search by that the catalog files under
    # another word (from a week of logs, December 2026).
    TOPIC_SYNONYMS = {
        **ArcGISHubPlugin.TOPIC_SYNONYMS,
        "right of way": ("easements",),
        "rights of way": ("easements",),
        "row": ("easements",),
        "culvert": ("storm drain",),
        "culverts": ("storm drain",),
        "plat": ("subdivisions",),
        "plats": ("subdivisions",),
        "centerline": ("streets",),
        "centerlines": ("streets",),
        # Asked three times in a week (log review 2026-12-29): no item
        # has both words, the layer is Buildings_Hosted.
        "building footprints": ("buildings",),
        "building footprint": ("buildings",),
        "footprints": ("buildings",),
        "footprint": ("buildings",),
        # Asked 2026-12-30: the layers are titled and tagged "HLB"
        # only (RealEstate_HLB_Parcels_Hosted, HLB_Regions), so the
        # name in full found park and land-use layers instead.
        "heritage land bank": ("HLB",),
        "heritage land bank parcels": ("HLB",),
        "land bank": ("HLB",),
        "land bank parcels": ("HLB",),
    }

    # Subjects asked for more than once that this portal does not
    # publish. Shown only when a search finds nothing with all the
    # topic's words, so a layer published later is found instead.
    _NO_SIGNALS = (
        "The Municipality publishes no traffic signal layer on this "
        "portal (no item for signals or traffic lights as of "
        "2026-12-21). Do not answer from a layer that only shares a "
        "word with the topic: say that signal locations are not "
        "available here. Nearest data: Streets_Hosted (speed limit, "
        "lanes, street class, maintenance agency) and the street "
        "intersection points (find_intersection)."
    )
    _NO_BEATS = (
        "The Municipality publishes no police beat or patrol area "
        "layer on this portal (none as of 2026-12-29). Do not answer "
        "from a layer that only shares a word with the topic: say "
        "that police beats are not available here. Nearest data: "
        "Police_Facilities_Hosted (station locations) and community "
        "council boundaries (find_address gives the council of an "
        "address)."
    )
    TOPICS_NOT_PUBLISHED = {
        "signal": _NO_SIGNALS,
        "traffic light": _NO_SIGNALS,
        "stoplight": _NO_SIGNALS,
        "stop light": _NO_SIGNALS,
        # Asked 2026-11, 2026-12-24 and 2026-12-30; a scan of every
        # public service (2026-12-07) found no such layer.
        "beat": _NO_BEATS,
        "patrol area": _NO_BEATS,
    }

    # ── Parcel tools ─────────────────────────────────────────────────────

    # A token with the complete shape of a parcel number: the only kind
    # picked out of surrounding text.
    _PARCEL_STRICT_RE = re.compile(
        r"[0-9]{3}-[0-9]{3}-[0-9]{2}(?:-[0-9]{3})?|[0-9]{8}|[0-9]{11}"
    )
    _PARCEL_TOKEN_RE = re.compile(
        r"(?<![0-9A-Za-z-])[0-9]+(?:-[0-9]+)*(?![0-9A-Za-z-])"
    )
    _PARCEL_ALONE_RE = re.compile(r"[0-9][0-9 \t.\-]*")

    @classmethod
    def _parcel_base_and_sub(cls, raw: Any) -> Optional[Tuple[str, str]]:
        """(8-digit base, 3-digit sub) read from a caller's parcel id.

        Every digit in the input used to be run together, so "Lot 5
        Block 12, 003-184-87" became 51200318487 and an address with a
        ZIP code became a parcel number: a lookup of a DIFFERENT parcel,
        answered as if it were the one asked for. Now:

        - an id on its own (digits with hyphens, spaces or dots) is
          read whole, leading zeros optional;
        - in free text, only a token with the full shape of a parcel
          number counts (XXX-XXX-XX, XXX-XXX-XX-XXX, 8 or 11 digits),
          and there must be exactly one;
        - more than 11 digits is not a parcel number (the extra ones
          used to be dropped silently).

        The sub is "000" when the caller gave only a base number; use
        ``_parcel_digits`` to tell that from a sub-parcel they named.
        """
        digits = cls._parcel_digits(raw)
        if digits is None:
            return None
        if len(digits) >= 9:
            # 9-11 digits: the 11-digit form, leading zeros dropped.
            padded = digits.rjust(11, "0")
            return padded[:8], padded[8:]
        # 5-8 digits: the 8-digit base, no sub-parcel.
        return digits.rjust(8, "0"), "000"

    @classmethod
    def _parcel_digits(cls, raw: Any) -> Optional[str]:
        """The 5 to 11 digits of a caller's parcel id, or None."""
        if raw is None:
            return None
        text = str(raw).strip()
        if cls._PARCEL_ALONE_RE.fullmatch(text):
            digits = re.sub(r"[^0-9]", "", text)
        else:
            strict = [
                t
                for t in cls._PARCEL_TOKEN_RE.findall(text)
                if cls._PARCEL_STRICT_RE.fullmatch(t)
            ]
            if len(set(strict)) != 1:
                return None
            digits = strict[0].replace("-", "")
        if len(digits) < 5 or len(digits) > 11:
            return None
        return digits

    _PARCEL_ID_UNREADABLE = (
        "Could not read a parcel ID from {parcel_id!r}. Pass the parcel "
        "ID on its own, like '001-213-29', '00121329', or '00121329000' "
        "(5 to 11 digits). An address is not a parcel ID: resolve it "
        "first with find_address, which returns the parcel_id."
    )

    @staticmethod
    def _normalize_parcel_variants(raw: Any) -> List[str]:
        """Generate MOA parcel ID format variants for cross-dataset
        lookup.

        MOA parcel IDs are stored in two related canonical forms across
        layers:
          - 8-digit base: ``XXXXXXXX`` (compact) or ``XXX-XXX-XX``
            (hyphenated) -- e.g. ``00318487`` / ``003-184-87``.
          - 11-digit extended: 8-digit base + 3-digit sub-parcel
            suffix (``000`` means no sub) -- e.g. ``00318487000`` /
            ``003-184-87-000``.

        TaxParcels stores 11-digit compact in ``Parcel_Num``/``Name``;
        PropertyInformation has all four variants in separate columns
        (``GIS_ParcelNum8``, ``GIS_ParcelNum8Formatted``,
        ``GIS_ParcelNum11``, ``GIS_ParcelNum11Formatted``). The model
        rarely knows which form a given layer uses, so we generate
        all four for use in ``WHERE field IN (...)``.

        Input handling: the ID may be written with hyphens, spaces or
        dots and with leading zeros dropped. Free text around it is
        accepted only when exactly one token in it has the full shape
        of a parcel number (see ``_parcel_base_and_sub``); returns []
        when no single ID can be read.
        """
        parts = AnchorageGISPlugin._parcel_base_and_sub(raw)
        if parts is None:
            return []
        base8, sub3 = parts

        variants: set = set()
        variants.add(base8)
        variants.add(f"{base8[0:3]}-{base8[3:6]}-{base8[6:8]}")
        variants.add(base8 + sub3)
        variants.add(
            f"{base8[0:3]}-{base8[3:6]}-{base8[6:8]}-{sub3}"
        )
        # Always also try the literal stripped input, in case the layer
        # stores some non-canonical form we did not anticipate.
        # Only when the input IS an id: for an id picked out of free
        # text ("Lot 5, 003-184-87") the whole sentence is not a form
        # any layer stores, and it was listed among the variants tried.
        literal = str(raw).strip()
        if literal and AnchorageGISPlugin._PARCEL_ALONE_RE.fullmatch(literal):
            variants.add(literal)
        return sorted(variants)
    # Field names MOA layers use for a parcel number, most useful
    # first. `Name` holds one on TaxParcels and something else on most
    # layers, so it is offered only together with another of these.
    _PARCEL_FIELD_NAMES = (
        "Parcel_ID",
        "Parcel_Num",
        "GIS_ParcelNum11",
        "GIS_ParcelNum8",
        "GIS_ParcelNum11Formatted",
        "GIS_ParcelNum8Formatted",
    )

    @classmethod
    def _parcel_fields_on_layer(cls, field_names: Any) -> List[str]:
        """The fields of a layer that hold a parcel number: the known
        MOA names first, then any other name containing 'parcel'
        (address, URL and count fields left out)."""
        names = [n for n in field_names if isinstance(n, str)]
        known = [n for n in cls._PARCEL_FIELD_NAMES if n in names]
        others = sorted(
            n
            for n in names
            if "parcel" in n.lower()
            and n not in known
            and not re.search(
                r"address|url|link|_count$", n, re.IGNORECASE
            )
        )
        return known + others

    async def _find_parcel(
        self, args: Dict[str, Any]
    ) -> Tuple[str, Dict[str, Any]]:
        """Look up a parcel across MOA format variants in one call.

        The same parcel can appear in different layers as
        ``001-213-29``, ``00121329``, ``003-184-87-000``, etc. The
        model rarely knows which form a given layer uses; this tool
        generates the four canonical forms from the input and tries
        them all in a single ``WHERE field IN (...)``. If none match,
        it falls back to a ``LIKE`` query on a distinctive substring
        and returns up to 5 candidates the model can inspect.
        """
        item_id = self._validate_item_id(
            (args.get("item_id") or "").strip()
        )
        parcel_field = (args.get("parcel_field") or "").strip()
        if not parcel_field:
            raise ToolInputError("parcel_field is required")
        parcel_id = (args.get("parcel_id") or "").strip()
        if not parcel_id:
            raise ToolInputError("parcel_id is required")
        out_fields = OutFieldsValidator.validate(
            args.get("out_fields") or "*"
        )
        limit = min(self._int_arg(args, "limit", 10), 100)

        layer_url = await self._resolve_layer_url(item_id)
        meta = await self._fetch_layer_meta(
            layer_url, require_fields=(parcel_field,)
        )
        field_names = {f.get("name") for f in meta.get("fields", [])}
        if parcel_field not in field_names:
            # Name the parcel fields THIS layer has. The message used
            # to list the names common across MOA layers, which could
            # include the one just refused ("'Parcel_Num' is not a
            # field ... common names: `Parcel_Num`, ...").
            here = self._parcel_fields_on_layer(field_names)
            if here:
                hint = (
                    "Parcel-number fields on this layer: "
                    + ", ".join(f"`{n}`" for n in here)
                    + "."
                )
            else:
                hint = (
                    "No field on this layer is named like a parcel "
                    "number"
                    + (
                        " (a few MOA layers keep it in `Name`, which "
                        "this layer has)"
                        if "Name" in field_names
                        else ""
                    )
                    + f". Call `get_layer_schema(item_id='{item_id}')` "
                    "to see its fields; it may not hold parcel numbers "
                    "at all."
                )
            raise ToolInputError(
                f"parcel_field {parcel_field!r} is not a field on "
                f"this layer (names are case-sensitive). {hint}"
            )

        variants = self._normalize_parcel_variants(parcel_id)
        if not variants:
            raise ToolInputError(
                self._PARCEL_ID_UNREADABLE.format(parcel_id=parcel_id)
            )

        # An 11-digit number names ONE record; a base number means every
        # record under it. Both used to go into one IN list, so on a
        # field holding the 8-digit base, asking for unit 001 of a
        # condominium returned all its units with nothing to say the
        # unit had been ignored. The 11-digit forms are now tried
        # alone; the base forms apply only when they match nothing.
        digits = self._parcel_digits(parcel_id) or ""
        base8, sub3 = self._parcel_base_and_sub(parcel_id)
        base_forms = [base8, f"{base8[0:3]}-{base8[3:6]}-{base8[6:8]}"]
        if len(digits) >= 9:
            passes = [
                [v for v in variants if v not in base_forms],
                base_forms,
            ]
        else:
            passes = [list(variants)]

        # The matched field must come back even when the caller narrows
        # out_fields: it is what `canonical` and `matched_values` are
        # read from. Without it a successful match reported
        # canonical=null, which the schema reserves for "nothing matched".
        fetch_fields = out_fields
        if fetch_fields != "*" and parcel_field not in fetch_fields.split(
            ","
        ):
            fetch_fields = f"{fetch_fields},{parcel_field}"
        data: Dict[str, Any] = {}
        features: List[Dict[str, Any]] = []
        on_base_only = False
        for attempt, values in enumerate(passes):
            # SQL-quote each value with '' escape.
            quoted = ",".join(
                "'" + v.replace("'", "''") + "'" for v in values
            )
            params = {
                "f": "json",
                "where": WhereValidator.validate(
                    f"{parcel_field} IN ({quoted})"
                ),
                "outFields": fetch_fields,
                "returnGeometry": "false",
                "resultRecordCount": str(limit),
            }
            resp = await self._send("get",
                f"{layer_url}/query", params=params
            )
            resp.raise_for_status()
            data = resp.json()
            if "error" in data:
                err = data["error"]
                raise RuntimeError(
                    "Parcel lookup query failed: "
                    + self._rewrite_arcgis_error(
                        err.get("message", "Unknown error"),
                        err.get("details", []),
                        resource_id=item_id,
                        has_where=True,
                    )
                )
            features = data.get("features", [])
            if features:
                on_base_only = attempt > 0
                break

        query_echo = {
            "item_id": item_id,
            "parcel_field": parcel_field,
            "parcel_id": parcel_id,
            "variants": [str(v) for v in variants],
            "limit": limit,
        }

        if features:
            matched_values: set = set()
            for f in features:
                v = (f.get("attributes") or {}).get(parcel_field)
                if v is not None:
                    matched_values.add(v)
            ordered = sorted(matched_values, key=str)
            # One parcel number can carry many rows (every unit of a
            # condo complex shares its master number). A full page, or
            # the server's own flag, means there may be more.
            match_caveats: List[Dict[str, Any]] = []
            # Sub-parcel 000 is the parcel itself, so finding it under
            # its base number in an 8-digit field is no surprise. Any
            # other sub-parcel was asked for and not found.
            if on_base_only and sub3 != "000":
                match_caveats.append(
                    {
                        "code": "base_number_match",
                        "count": len(features),
                        "message": (
                            f"`{parcel_field}` holds no record numbered "
                            f"`{base8}{sub3}`. What follows matched on "
                            f"the base number `{base_forms[1]}`, not "
                            f"the sub-parcel `{sub3}`. Either that "
                            f"sub-parcel does not exist, or this field "
                            f"stores only the 8-digit base and cannot "
                            f"tell units apart: look it up on an "
                            f"11-digit field (Parcel_ID, "
                            f"GIS_ParcelNum11) to get one unit."
                        ),
                    }
                )
            if len(features) >= limit or data.get("exceededTransferLimit"):
                match_caveats.append(
                    {
                        "code": "limit_reached",
                        "count": len(features),
                        "limit": limit,
                        "message": (
                            f"Returned {len(features)} record(s), which "
                            f"is the limit ({limit}); more records may "
                            f"share this parcel number (condo units, "
                            f"lease and economic records). Do not "
                            f"treat this as the full count -- raise "
                            f"`limit` (max 100)."
                        ),
                    }
                )
            structured = {
                "query": query_echo,
                "summary": {
                    "returned": len(features),
                    "matched": True,
                    "matched_values": [self._scalar(v) for v in ordered],
                    "canonical": (
                        self._scalar(ordered[0]) if ordered else None
                    ),
                },
                "rows": [
                    dict(f.get("attributes") or {}) for f in features
                ],
                "caveats": match_caveats,
            }
            lines = [
                f"## Parcel lookup: `{parcel_id}` -> "
                f"{len(features)} record(s) "
                + (
                    "matched on the base number, not the sub-parcel"
                    if on_base_only and sub3 != "000"
                    else ("returned" if match_caveats else "found")
                ),
                f"**Layer:** `{item_id}`",
                f"**Field:** `{parcel_field}`",
                f"**Variants tried ({len(variants)}):** "
                + ", ".join(f"`{v}`" for v in variants),
            ]
            if ordered:
                canonical = ordered[0]
                lines.append(
                    "**Matched stored format(s):** "
                    + ", ".join(f"`{v}`" for v in ordered)
                )
                lines.append(
                    f"**Canonical form for this layer:** "
                    f"`{canonical}` -- use this verbatim for "
                    f"follow-up queries here."
                )
            lines.extend(f"**Note:** {c['message']}" for c in match_caveats)
            lines.append("")
            for i, f in enumerate(features, 1):
                attrs = f.get("attributes") or {}
                lines.append(f"### Record {i}")
                for k, v in attrs.items():
                    lines.append(f"  {k}: {v}")
                lines.append("")
            return "\n".join(lines), structured

        # Not found via exact match: look for near misses.
        (
            candidates,
            substring_used,
            more_candidates,
            search_failed,
        ) = await self._parcel_like_candidates(
            layer_url, parcel_field, parcel_id
        )

        like_hint = substring_used.split(" or ")[0]
        lines = [
            f"## Parcel lookup: no exact match for `{parcel_id}`",
            f"**Layer:** `{item_id}`",
            f"**Field:** `{parcel_field}`",
            f"**Tried variants ({len(variants)}):** "
            + ", ".join(f"`{v}`" for v in variants),
            "",
        ]
        if candidates:
            lines.append(
                f"**LIKE fallback** on `{substring_used}` returned "
                f"{len(candidates)} candidate(s):"
            )
            lines.append("")
            for v in candidates:
                lines.append(f"- `{v}`")
            lines += [
                "",
                "_These contain the same digits; they are near misses, "
                "not the parcel asked for. Use one only if it is "
                "plainly the parcel meant, with its EXACT value._",
            ]
            if more_candidates:
                lines.append(
                    "_The search was cut short: other values "
                    "containing these digits may exist beyond the "
                    f"{len(candidates)} listed._"
                )
        elif search_failed:
            lines += [
                "_The search for near matches could not be completed "
                f"({search_failed}), so there are no candidates to "
                "show. That is not evidence the parcel is absent: try "
                "again, or "
                f"`get_distinct_values(item_id='{item_id}', "
                f"field='{parcel_field}', like='{like_hint}')`._",
            ]
        else:
            lines += [
                "_No candidates via LIKE fallback either. The parcel "
                "may not exist in this layer, or the field stores the "
                "ID in an unrecognised format. Try "
                f"`get_distinct_values(item_id='{item_id}', "
                f"field='{parcel_field}', "
                f"like='{like_hint}')` to discover "
                f"the storage format._",
            ]

        if candidates:
            miss_message = (
                f"No exact match for {parcel_id!r} in any of "
                f"{len(variants)} format variants. A LIKE search on "
                f"{substring_used} found {len(candidates)} "
                "near miss(es), listed in `candidates`"
                + (" (there may be more)" if more_candidates else "")
                + ". They are not the parcel asked for: use one only "
                "if it is plainly the parcel meant, with its EXACT "
                "value."
            )
        elif search_failed:
            miss_message = (
                f"No exact match for {parcel_id!r}. The search for near "
                f"matches could not be completed ({search_failed}), "
                "which is not evidence the parcel is absent; try again "
                f"or get_distinct_values(item_id='{item_id}', "
                f"field='{parcel_field}', like='{like_hint}')."
            )
        else:
            miss_message = (
                f"No exact match for {parcel_id!r} and no LIKE "
                "candidates. The parcel may not exist in this layer, or "
                "the field stores the id in an unrecognised format; try "
                f"get_distinct_values(item_id='{item_id}', "
                f"field='{parcel_field}', "
                f"like='{like_hint}') to discover it."
            )
        caveat: Dict[str, Any] = {
            "code": "parcel_not_found",
            "message": miss_message,
            "count": len(candidates),
        }
        if candidates:
            caveat["candidates"] = [
                {parcel_field: self._scalar(v)} for v in candidates
            ]
        structured = {
            "query": query_echo,
            "summary": {
                "returned": 0,
                "matched": False,
                "matched_values": [],
                "canonical": None,
            },
            "rows": [],
            "caveats": [caveat],
        }
        return "\n".join(lines), structured

    PARCEL_CANDIDATES_SHOWN = 5
    PARCEL_CANDIDATE_ROWS = 50

    async def _parcel_like_candidates(
        self, layer_url: str, parcel_field: str, parcel_id: str
    ) -> Tuple[List[Any], str, bool, str]:
        """Near misses for a parcel id that matched nothing exactly.

        Returns (distinct values, the digits searched for, whether more
        values exist than are returned, a failure description or "").

        What this replaced searched for the first six digits the caller
        typed, compact only, so it could never match a field stored
        with hyphens; took five rows with no ordering, so the same
        value could fill all five; and treated a failed search as
        "no candidates", which reads as "the parcel does not exist".
        """
        parts = self._parcel_base_and_sub(parcel_id)
        if parts is None:
            return [], "", False, ""
        base8 = parts[0]
        compact = base8.lstrip("0")
        if len(compact) < 4:
            # Three digits match thousands of parcels; no shortlist of
            # five drawn from them means anything.
            return [], base8, False, ""
        hyphenated = f"{base8[0:3]}-{base8[3:6]}-{base8[6:8]}".lstrip("0-")
        where = WhereValidator.validate(
            f"{parcel_field} LIKE '%{compact}%' "
            f"OR {parcel_field} LIKE '%{hyphenated}%'"
        )
        searched = f"{compact} or {hyphenated}"
        try:
            resp = await self._send(
                "get",
                f"{layer_url}/query",
                params={
                    "f": "json",
                    "where": where,
                    "outFields": parcel_field,
                    "returnGeometry": "false",
                    "orderByFields": parcel_field,
                    "resultRecordCount": str(self.PARCEL_CANDIDATE_ROWS),
                },
            )
            resp.raise_for_status()
            data = resp.json()
            if "error" in data:
                err = data["error"]
                message = (
                    err.get("message") if isinstance(err, dict) else None
                )
                raise RuntimeError(message or "ArcGIS returned an error")
        except Exception as e:
            logger.warning(
                "find_parcel candidate search failed: %s",
                type(e).__name__,
            )
            return [], searched, False, str(e) or type(e).__name__
        rows = data.get("features") or []
        values = list(
            dict.fromkeys(
                v
                for v in (
                    (r.get("attributes") or {}).get(parcel_field)
                    for r in rows
                )
                if v is not None
            )
        )
        shown = values[: self.PARCEL_CANDIDATES_SHOWN]
        more = len(values) > len(shown) or (
            len(rows) >= self.PARCEL_CANDIDATE_ROWS
            or bool(data.get("exceededTransferLimit"))
        )
        return shown, searched, more, ""

    # ── footprint_for_parcel: lot coverage / ADU headroom ────────────────
    #
    # TODO follow-ups (deliberately not built yet):
    # - coverage_for_area(grid_map | community_council): batch rollup that
    #   pages parcels and reuses this per-parcel clip. aggregate_by_polygon
    #   is NOT a substitute -- it pulls source features to a 5,000 cap with
    #   no geographic prefilter and assigns whole buildings by centroid,
    #   double-dumping shared footprints.
    # - Detached-only fast path: server-side outStatistics
    #   SUM(Shape__Area) / 4.26 where Total_Living_Units = 1 and a single
    #   building intersects -- faster for bulk screening.
    # - Pluggable footprint source (FEMA USA Structures / Overture) behind
    #   the same tool signature, for QA / gap-fill.

    # Residential base maximum lot coverage by zoning district, from AMC
    # 21.06.020 Table 21.06-1 (https://ecode360.com/49423901). Hardcoded
    # snapshot of the published table -- TODO: re-sync if Title 21 amends
    # it (the eCode MCP serves the live text but is a separate connector
    # this server cannot call). R4A is intentionally absent: the table
    # sets no maximum lot coverage for it.
    #
    # The table sets the cap PER USE within a district. For most
    # districts every row carries the same figure, and that figure is
    # here. In R2M, R3, R3A and R4 the rows differ; this dict holds the
    # "all other uses" row and LOT_COVERAGE_USE_CAPS holds the rest.
    # Last checked against the published text 2026-11-18 (code updated
    # 2026-11-10).
    LOT_COVERAGE_CAPS = {
        "R1": 0.40,
        "R1A": 0.40,
        "R2A": 0.40,
        "R2D": 0.40,
        "R2M": 0.40,
        "R3A": 0.50,
        "R3": 0.60,  # multifamily / townhouse / all other uses
        "R4": 0.60,  # multifamily / townhouse / all other uses
        "R5": 0.30,
        "R6": 0.30,
        "R7": 0.30,
        "R8": 0.05,
        "R9": 0.10,
    }
    # Districts whose cap depends on the dwelling type. `low_land_uses`
    # are the assessor Land_Use values read as the low-cap dwelling
    # types; vacant or unrecorded land also takes the low cap, because
    # stating the higher one for a lot that turns out to hold a
    # single-family house overstates what may be built. The assessor
    # cannot tell a townhouse from a single-family attached dwelling,
    # so `wording` always names both figures.
    _SINGLE_FAMILY_LAND_USES = frozenset(
        {
            "Residential 1 Family",
            "Single Family Resid. with ADU",
            "Mobile Home on Private lot",
        }
    )
    _UNDETERMINED_LAND_USES = frozenset({"Residential Vacant Land"})
    LOT_COVERAGE_USE_CAPS = {
        "R3": {
            "low": 0.40,
            "low_land_uses": _SINGLE_FAMILY_LAND_USES
            | {"Residential 2 Family"},
            "wording": (
                "40% for single-family (attached or detached) and "
                "two-family dwellings; 60% for townhouse, multifamily "
                "and all other uses"
            ),
        },
        "R4": {
            "low": 0.40,
            "low_land_uses": _SINGLE_FAMILY_LAND_USES,
            "wording": (
                "40% for single-family dwellings (attached or "
                "detached); 60% for townhouse, multifamily and all "
                "other uses"
            ),
        },
        # Townhouse is the only higher row in these two, and the
        # assessor Land_Use cannot identify a townhouse, so the base
        # figure always stands and the wording carries the exception.
        "R2M": {
            "low": 0.40,
            "low_land_uses": frozenset(),
            "wording": (
                "40% for every use except townhouse dwellings, "
                "which are 60%"
            ),
        },
        "R3A": {
            "low": 0.50,
            "low_land_uses": frozenset(),
            "wording": (
                "50% for mixed-use, multifamily and all other uses; "
                "60% for townhouse dwellings"
            ),
        },
    }
    # Table 21.06-1 note 3: on the "Residential uses" row of these
    # districts the cap rises to 50% on lots under 10,000 sqft IF the
    # principal structure is < 16 ft tall. The published table attaches
    # the note to R-1 and R-1A only; the R-2 rows read a plain 40%.
    LOT_COVERAGE_NOTE3_DISTRICTS = frozenset({"R1", "R1A"})
    LOT_COVERAGE_UNRESTRICTED = frozenset({"R4A"})
    NOTE3_LOT_SQFT = 10000.0
    NOTE3_CAP = 0.50

    # Integer scaling for pyclipper: 1 clipper unit = 1 mm in EPSG:3338
    # meters, so area comes back in mm^2 / CLIP_SCALE^2.
    CLIP_SCALE = 1000.0
    # A building that merely grazes a shared lot line clips to a sliver;
    # anything under this area (m^2) still counts toward footprint area
    # but not toward building_count.
    FOOTPRINT_COUNT_MIN_M2 = 1.0
    FOOTPRINT_BUILDING_LIMIT = 500
    # Rows fetched for one parcel number. A parcel whose land is in
    # several pieces is published as several rows with the SAME
    # Parcel_ID, one polygon each, and all of them are the lot (39 such
    # parcels in November 2026, up to 8 rows). Different Parcel_IDs under
    # one root number are condo units, which are listed, not measured.
    FOOTPRINT_PARCEL_ROW_LIMIT = 50
    # Assessor categories that ARE the land. An 'Economic' row is not
    # stacked on a 'Parcel' row: on 2026-11-28 none of the 778 had one
    # under it (a point inside each was tested), 757 carry a Lot_Size,
    # and 313 are single-family homes. Treating them as overlays made
    # this tool refuse every one of them (Anchorage City Hall among
    # them) and send the caller to a land parcel that does not exist.
    # 'Lease' rows are the stacked ones: 524 of 601 sit on a Parcel row.
    FOOTPRINT_LAND_CATEGORIES = ("Parcel", "Economic")
    # Fields fetched from the assessor parcel layer for the report.
    FOOTPRINT_PARCEL_FIELDS = (
        "Parcel_ID",
        "GIS_ParcelNum11",
        "Parcel_Address",
        "Property_Type",
        "Land_Use",
        "Total_Living_Units",
        "Lot_Size",
        "Zoning_District",
        "Grid_Map",
        "Condo_Unit_Number",
        "Parcel_ID_URL",
        "GIS_Category",
    )

    @classmethod
    def _normalize_zoning_district(cls, raw: Any) -> Tuple[str, str]:
        """Normalize a stored ``Zoning_District`` value for cap lookup.

        Returns ``(base_zone, code_area)`` where ``code_area`` is
        ``'bowl'``, ``'chugiak-eagle river'`` (``CE...`` districts,
        AMC ch. 21.10) or ``'girdwood'`` (``G...`` districts, ch.
        21.09). Strips hyphens/spaces and one trailing ``SL``
        (special limitations) suffix. Stored examples: ``R2D``,
        ``R6SL``, ``CER1``, ``CE-R1A``, ``CE RO``, ``GR1``.
        """
        z = re.sub(r"[\s\-]+", "", str(raw or "").upper())
        code_area = "bowl"
        if z.startswith("CE"):
            code_area = "chugiak-eagle river"
            z = z[2:]
        elif z.startswith("G"):
            # No Anchorage Bowl district code starts with G (verified
            # against the live distinct Zoning_District values).
            code_area = "girdwood"
            z = z[1:]
        if z.endswith("SL") and len(z) > 2:
            z = z[:-2]
        return z, code_area

    @classmethod
    def _ring_to_clipper_path(
        cls, ring: List[List[float]]
    ) -> Optional[List[Tuple[int, int]]]:
        """One coordinate ring -> integer pyclipper path (or None)."""
        path = [
            (
                int(round(pt[0] * cls.CLIP_SCALE)),
                int(round(pt[1] * cls.CLIP_SCALE)),
            )
            for pt in ring
        ]
        # Drop the duplicated closing vertex if present.
        if len(path) > 1 and path[0] == path[-1]:
            path.pop()
        return path if len(path) >= 3 else None

    @classmethod
    def _esri_rings_to_clipper_paths(
        cls, rings: List[List[List[float]]]
    ) -> List[List[Tuple[int, int]]]:
        """Esri ``rings`` -> pyclipper paths, orientation preserved.

        Intended for the CLIP side of an intersection with
        PFT_EVENODD, which is orientation-agnostic, so outer rings
        and holes need no normalization.
        """
        paths = []
        for ring in rings or []:
            p = cls._ring_to_clipper_path(ring)
            if p is not None:
                paths.append(p)
        return paths

    @classmethod
    def _geojson_to_clipper_paths(
        cls, geometry: Dict[str, Any]
    ) -> List[List[Tuple[int, int]]]:
        """GeoJSON Polygon/MultiPolygon -> oriented pyclipper paths.

        Each polygon's exterior ring is forced CCW and its holes CW,
        so a PFT_NONZERO fill unions overlapping polygons instead of
        cancelling them (source data orientation is not trusted).
        """
        gtype = (geometry or {}).get("type", "")
        coords = (geometry or {}).get("coordinates") or []
        if gtype == "Polygon":
            polys = [coords]
        elif gtype == "MultiPolygon":
            polys = list(coords)
        else:
            return []
        paths = []
        for poly in polys:
            for i, ring in enumerate(poly):
                p = cls._ring_to_clipper_path(ring)
                if p is None:
                    continue
                want_ccw = i == 0  # exterior first, then holes
                if pyclipper.Orientation(p) != want_ccw:
                    p.reverse()
                paths.append(p)
        return paths

    @classmethod
    def _clip_intersection_area_m2(
        cls,
        subject_paths: List[List[Tuple[int, int]]],
        clip_paths: List[List[Tuple[int, int]]],
    ) -> float:
        """Area of (subject ∩ clip) in m^2 via robust integer clipping.

        Subject paths must be oriented (``_geojson_to_clipper_paths``)
        so PFT_NONZERO unions overlapping subject polygons -- summing
        per-polygon clips would double-count overlaps. Holes in the
        solution come back oppositely oriented, so the signed ring
        areas net out correctly.
        """
        if not subject_paths or not clip_paths:
            return 0.0
        pc = pyclipper.Pyclipper()
        pc.AddPaths(subject_paths, pyclipper.PT_SUBJECT, True)
        pc.AddPaths(clip_paths, pyclipper.PT_CLIP, True)
        solution = pc.Execute(
            pyclipper.CT_INTERSECTION,
            pyclipper.PFT_NONZERO,
            pyclipper.PFT_EVENODD,
        )
        area = sum(pyclipper.Area(p) for p in solution)
        return abs(area) / (cls.CLIP_SCALE**2)

    async def _footprint_overlay_records(
        self, parcel_url: str, quoted: str
    ) -> List[Dict[str, Any]]:
        """Records carrying this number that are not land parcels.

        The assessor layer stacks Lease records on top of the land
        they occupy (about 600 of them). The lookup above leaves them
        out, so one of those numbers used to come back as "no parcel
        found" -- for a record that find_parcel then found.
        """
        try:
            data = await self._request_json_with_retry(
                f"{parcel_url}/query",
                method="post",
                data={
                    "f": "json",
                    "where": WhereValidator.validate(
                        f"GIS_ParcelNum11 IN ({quoted}) "
                        f"OR Parcel_ID IN ({quoted})"
                    ),
                    "outFields": "Parcel_ID,GIS_Category,Parcel_Address",
                    "returnGeometry": "false",
                    "resultRecordCount": "11",
                },
            )
        except Exception as e:
            # The answer without this is the plain "not found", which is
            # no worse than before.
            logger.warning(
                "footprint_for_parcel overlay lookup failed: %s",
                type(e).__name__,
            )
            return []
        return [
            f.get("attributes") or {} for f in data.get("features") or []
        ]

    def _footprint_not_a_parcel(
        self, parcel_id: str, overlay: List[Dict[str, Any]]
    ) -> Tuple[str, Dict[str, Any]]:
        kinds = sorted(
            {str(a.get("GIS_Category") or "unclassified") for a in overlay}
        )
        kind_txt = " / ".join(kinds)
        addresses = list(
            dict.fromkeys(
                a.get("Parcel_Address")
                for a in overlay
                if a.get("Parcel_Address")
            )
        )
        where_hint = (
            f"Parcel_Address = '{addresses[0]}' "
            f"AND GIS_Category IN ('Parcel','Economic')"
            if addresses
            else "GIS_Category IN ('Parcel','Economic')"
        )
        message = (
            f"{parcel_id!r} is in the assessor layer as a record of "
            f"category {kind_txt}, not a land parcel. A Lease record is "
            f"stacked on the land it occupies, so lot coverage is not "
            f"computed for this number. Look for the land record at the "
            f"same place"
            + (f" (address {addresses[0]})" if addresses else "")
            + " and call footprint_for_parcel with its Parcel_ID. Some "
            "leases sit on land that has no parcel record of its own; "
            "for those there is no lot to measure."
        )
        lines = [
            f"## Lot coverage: `{parcel_id}` is not a land parcel",
            f"**Record type:** {kind_txt}"
            + (f"  |  **Address:** {addresses[0]}" if addresses else ""),
            "",
            f"_{message}_",
            "",
            f"_To find it: `query_data(item_id="
            f"'{self.plugin_config.property_item_id}', "
            f"where=\"{where_hint}\")`, or `spatial_query_point` on the "
            f"parcel layer at the address. If neither returns a land "
            f"record, none is mapped there._",
        ]
        return "\n".join(lines), {
            "query": {"parcel_id": parcel_id},
            "result": None,
            "caveats": [
                {
                    "code": "not_a_land_parcel",
                    "count": len(overlay),
                    "message": message,
                    "candidates": [
                        {
                            "parcel_id": a.get("Parcel_ID"),
                            "category": a.get("GIS_Category"),
                            "address": a.get("Parcel_Address"),
                        }
                        for a in overlay
                    ],
                }
            ],
        }

    async def _footprint_for_parcel(
        self, args: Dict[str, Any]
    ) -> Tuple[str, Dict[str, Any]]:
        """Lot coverage and footprint headroom for a single parcel.

        Returns (text, structured) conforming to
        FOOTPRINT_OUTPUT_SCHEMA. Unlike the table tools this one
        answers about ONE parcel, so the payload carries `result`
        (an object, or null when no parcel matched) not `rows`."""
        """Real lot coverage + ADU footprint headroom for one parcel.

        Spatially joins MOA building footprints to the parcel polygon
        (the buildings layer has no parcel key), CLIPS each building
        to the lot (attached / zero-lot-line rows share one polygon
        across several platted lots), sums the clipped area in
        EPSG:3338 (Alaska Albers, equal-area), and compares against
        the zoning district's maximum-lot-coverage cap.

        Never trusts ``Shape__Area``: both layers are published in
        Web Mercator (3857), where stored areas run ~4.26x true
        ground area at Anchorage's latitude.
        """
        parcel_id = (args.get("parcel_id") or "").strip()
        if not parcel_id:
            raise ToolInputError("parcel_id is required")
        variants = self._normalize_parcel_variants(parcel_id)
        if not variants:
            raise ToolInputError(
                self._PARCEL_ID_UNREADABLE.format(parcel_id=parcel_id)
            )

        parcel_item_id = self.plugin_config.property_item_id
        parcel_url = await self._resolve_layer_url(parcel_item_id)
        quoted = ",".join(
            "'" + v.replace("'", "''") + "'" for v in variants
        )
        land = ",".join(f"'{c}'" for c in self.FOOTPRINT_LAND_CATEGORIES)
        where = WhereValidator.validate(
            f"(GIS_ParcelNum11 IN ({quoted}) OR Parcel_ID IN ({quoted})) "
            f"AND GIS_Category IN ({land})"
        )
        data = await self._request_json_with_retry(
            f"{parcel_url}/query",
            method="post",
            data={
                "f": "json",
                "where": where,
                "outFields": ",".join(self.FOOTPRINT_PARCEL_FIELDS),
                "returnGeometry": "true",
                "outSR": "3338",
                "resultRecordCount": str(self.FOOTPRINT_PARCEL_ROW_LIMIT),
            },
        )
        features = data.get("features") or []

        if not features:
            overlay = await self._footprint_overlay_records(
                parcel_url, quoted
            )
            if overlay:
                return self._footprint_not_a_parcel(parcel_id, overlay)
            return "\n".join([
                f"## Lot coverage: no parcel found for `{parcel_id}`",
                f"**Variants tried ({len(variants)}):** "
                + ", ".join(f"`{v}`" for v in variants),
                "",
                f"_No assessment record matched in the parcel layer. "
                f"Try `find_parcel(item_id='{parcel_item_id}', "
                f"parcel_field='Parcel_ID', parcel_id='{parcel_id}')` "
                f"-- its LIKE fallback surfaces near-miss candidates._",
            ]), {
                "query": {"parcel_id": parcel_id},
                "result": None,
                "caveats": [
                    {
                        "code": "parcel_not_found",
                        "count": len(variants),
                        "message": (
                            f"No assessment record matched "
                            f"{parcel_id!r} in the parcel layer "
                            f"after trying {len(variants)} MOA "
                            f"format variants."
                        ),
                    }
                ],
            }

        # An 11-digit number names ONE record. A condominium or leased
        # unit carries its parent's number in GIS_ParcelNum11, so the
        # WHERE above also returns the units filed under the parcel
        # asked for. The ambiguity message then listed that parcel as
        # a candidate and told the caller to re-call with it -- which
        # gave the same message again (00908111000, Loussac Library).
        # (9 or 10 digits are the same number with leading zeros
        # dropped, which _parcel_base_and_sub restores.)
        digits = self._parcel_digits(parcel_id) or ""
        if len(digits) >= 9:
            base8, sub3 = self._parcel_base_and_sub(parcel_id)
            exact = [
                f
                for f in features
                if (f.get("attributes") or {}).get("Parcel_ID")
                == base8 + sub3
            ]
            if exact:
                features = exact

        distinct_ids = {
            (f.get("attributes") or {}).get("Parcel_ID")
            for f in features
        }
        if len(features) > 1 and len(distinct_ids) > 1:
            lines = [
                f"## Lot coverage: `{parcel_id}` matched "
                f"{len(features)} parcel records",
                "",
                "_Multiple distinct parcels matched (typically condo "
                "units under one root number). Condo units have no "
                "independent lot, so coverage is not computed. Pick "
                "one record and re-call with its exact Parcel_ID:_",
                "",
            ]
            candidates = []
            for f in features:
                a = f.get("attributes") or {}
                unit = a.get("Condo_Unit_Number")
                unit_txt = f"  unit: {unit}" if unit else ""
                lines.append(
                    f"- `{a.get('Parcel_ID')}` -- "
                    f"{a.get('Parcel_Address')}{unit_txt}  "
                    f"({a.get('Land_Use')})"
                )
                candidates.append({
                    "parcel_id": a.get("Parcel_ID"),
                    "address": a.get("Parcel_Address"),
                    "unit": unit,
                    "land_use": a.get("Land_Use"),
                })
            # The candidate list must live in the STRUCTURED half too:
            # structured-output clients render only structuredContent,
            # so a message saying "the Parcel_IDs listed" with the list
            # only in the markdown half points at nothing.
            id_preview = ", ".join(
                str(c["parcel_id"]) for c in candidates[:8]
            )
            if len(candidates) > 8:
                id_preview += f", ... and {len(candidates) - 8} more"
            return "\n".join(lines), {
                "query": {"parcel_id": parcel_id},
                "result": None,
                "caveats": [
                    {
                        "code": "parcel_ambiguous",
                        "count": len(features),
                        "message": (
                            f"{len(features)} parcels matched "
                            f"{parcel_id!r}; re-call with one exact "
                            f"Parcel_ID: {id_preview}."
                        ),
                        "candidates": candidates,
                    }
                ],
            }

        feat = features[0]
        attrs = feat.get("attributes") or {}
        addr = attrs.get("Parcel_Address") or "address unknown"
        canonical_id = attrs.get("Parcel_ID") or parcel_id

        # About 1,070 rows of the layer are outlines with no assessment
        # data: Parcel_ID is '', and address, land use, lot size and
        # zoning are all missing. The number is on the map (and on the
        # address points) but not on the assessor's roll. Such a row
        # used to fall into the branch below and be described as a
        # condo unit (075-071-37-000, log review 2026-12-29).
        if not str(attrs.get("Parcel_ID") or "").strip():
            return "\n".join([
                f"## Lot coverage: `{parcel_id}` has no assessment record",
                "",
                "_The parcel layer has an outline filed under this "
                "number but no assessment data for it: no address, land "
                "use, lot size or zoning. It is not a condominium unit; "
                "the number is on the map but not on the assessor's "
                "roll (a new or retired number, a tract or a right of "
                "way). Lot coverage cannot be worked out for it._",
                "",
                f"_To see what the assessor has at the place, call "
                f"`spatial_query_point(item_id='{parcel_item_id}', "
                f"lon=..., lat=..., distance=30, units='meters')` with "
                f"the point of an address there (find_address gives "
                f"it)._",
            ]), {
                "query": {"parcel_id": parcel_id},
                "result": None,
                "caveats": [
                    {
                        "code": "no_assessment_record",
                        "message": (
                            f"The parcel layer has an outline for "
                            f"{parcel_id} but no assessment data (no "
                            f"address, land use, lot size or zoning), "
                            f"so lot coverage cannot be worked out. It "
                            f"is not a condominium unit. Query the "
                            f"layer by point (spatial_query_point with "
                            f"a distance) to see the records at the "
                            f"place."
                        ),
                    }
                ],
            }

        try:
            lot_sqft = float(attrs.get("Lot_Size") or 0)
        except (TypeError, ValueError):
            lot_sqft = 0.0
        if lot_sqft <= 0:
            unit = attrs.get("Condo_Unit_Number")
            unit_txt = f" (condo unit {unit})" if unit else ""
            return "\n".join([
                f"## Lot coverage: `{canonical_id}` ({addr}) has no "
                f"independent lot",
                "",
                f"**Land use:** {attrs.get('Land_Use')}{unit_txt}  |  "
                f"**Lot size (assessor):** "
                + (
                    "not recorded"
                    if attrs.get("Lot_Size") is None
                    else f"{attrs.get('Lot_Size')!r}"
                ),
                "",
                "_The assessor records no lot area for this parcel "
                "(typical for condo units and some leases), so lot "
                "coverage and ADU headroom are undefined for it. For "
                "a condo, the buildable envelope belongs to the "
                "common-interest parcel, not the unit._",
            ]), {
                "query": {"parcel_id": parcel_id},
                "result": None,
                "caveats": [
                    {
                        "code": "no_independent_lot",
                        "message": (
                            f"Parcel {canonical_id} ({addr}) has no "
                            f"independent lot area on the assessor "
                            f"record, so lot coverage is undefined "
                            f"for it."
                        ),
                    }
                ],
            }

        # The lot is EVERY row carrying this Parcel_ID, not the first.
        # A parcel in several pieces is one row per piece, and Lot_Size is
        # the whole parcel's: measuring the first polygon against it made
        # a mall on 8 polygons read 5.8% covered, from one building on a
        # seventh of its land.
        part_rings = [
            ((f.get("geometry") or {}).get("rings") or [])
            for f in features
        ]
        part_rings = [r for r in part_rings if r]
        rings = [ring for rings_of_part in part_rings for ring in rings_of_part]
        if not rings:
            raise ToolInputError(
                f"Parcel {canonical_id} has no polygon geometry in "
                f"the parcel layer, so buildings cannot be joined."
            )
        parcel_parts = len(part_rings)
        if parcel_parts > 1:
            # A true union, not concatenation: should two rows overlap (a
            # duplicated row, say), concatenated rings cancel each other
            # under the even-odd rule the clip and the upstream filter use.
            unioned = self._union_esri_rings(rings)
            if unioned:
                rings = unioned

        # Spatial join: buildings intersecting the parcel polygon.
        # Both filter and output stay in EPSG:3338 -- the filter via
        # inSR, the geometry via outSR -- so the clip below runs in an
        # equal-area SR and planar area ≈ true ground area.
        bldg_item_id = self.plugin_config.buildings_item_id
        bldg_url = await self._resolve_layer_url(bldg_item_id)
        esri_filter = json.dumps(
            {"rings": rings, "spatialReference": {"wkid": 3338}},
            separators=(",", ":"),
        )
        bldg_feats = await self._paged_geojson_fetch(
            bldg_url,
            where="1=1",
            out_fields="OBJECTID,Category",
            limit=self.FOOTPRINT_BUILDING_LIMIT,
            method="post",
            extra_params={
                "geometry": esri_filter,
                "geometryType": "esriGeometryPolygon",
                "inSR": "3338",
                "spatialRel": "esriSpatialRelIntersects",
                "outSR": "3338",
                # Override the pager's degree-based simplification:
                # 0 = full-detail geometry (units here are meters).
                "maxAllowableOffset": "0",
            },
        )

        # Clip every building to the lot line and take the UNION area
        # (one Execute over all buildings; per-building areas are for
        # the count/detail only, where clip slivers are excluded).
        parcel_paths = self._esri_rings_to_clipper_paths(rings)
        if not parcel_paths:
            raise ToolInputError(
                f"Parcel {canonical_id} geometry has no usable rings."
            )
        all_paths: List[List[Tuple[int, int]]] = []
        building_count = 0
        for f in bldg_feats:
            bpaths = self._geojson_to_clipper_paths(
                f.get("geometry") or {}
            )
            if not bpaths:
                continue
            clipped = self._clip_intersection_area_m2(
                bpaths, parcel_paths
            )
            if clipped >= self.FOOTPRINT_COUNT_MIN_M2:
                building_count += 1
            all_paths.extend(bpaths)
        footprint_m2 = self._clip_intersection_area_m2(
            all_paths, parcel_paths
        )
        footprint_sqft = footprint_m2 * self.M2_TO_SQFT
        coverage = footprint_sqft / lot_sqft

        # Cross-check the assessor Lot_Size against the mapped polygon.
        # Esri ring convention: outer CW (negative shoelace), holes CCW,
        # so the signed sum nets holes out; abs() gives the area.
        parcel_geom_sqft = (
            abs(sum(self._ring_area(r) for r in rings))
            * self.M2_TO_SQFT
        )

        # A parcel in several pieces whose assessor Lot_Size does not match
        # the land mapped under its Parcel_ID. Two kinds exist in the data:
        # the Lot_Size is the total of the pieces (then nothing is wrong),
        # or it matches ONE piece and the others ride along on the same
        # number. In the second kind the footprint above covers land the
        # Lot_Size does not, so dividing one by the other overstates
        # coverage, and whether the pieces are one lot or several -- which
        # decides what a coverage cap even applies to -- cannot be read
        # from this layer. So: coverage is reported against the land that
        # was actually measured, and no cap-based figure is offered.
        lot_basis_uncertain = (
            parcel_parts > 1
            and parcel_geom_sqft > 0
            and abs(parcel_geom_sqft - lot_sqft) > 0.15 * lot_sqft
        )
        if lot_basis_uncertain:
            coverage = footprint_sqft / parcel_geom_sqft

        zone_raw = attrs.get("Zoning_District")
        base_zone, code_area = self._normalize_zoning_district(zone_raw)
        bowl_cap = self.LOT_COVERAGE_CAPS.get(base_zone)
        cap: Optional[float] = None
        cap_note = ""
        if code_area != "bowl":
            table = (
                "AMC ch. 21.10 (Chugiak-Eagle River)"
                if code_area == "chugiak-eagle river"
                else "AMC ch. 21.09 (Girdwood)"
            )
            cap_note = (
                f"zoning `{zone_raw}` is a {code_area.title()} "
                f"district -- verify its cap in {table}"
            )
            if bowl_cap is not None:
                cap_note += (
                    f"; the Bowl table value for {base_zone} would be "
                    f"{bowl_cap:.0%} but does not automatically apply"
                )
        elif base_zone in self.LOT_COVERAGE_UNRESTRICTED:
            cap_note = (
                f"{base_zone} has no maximum lot coverage in Table "
                f"21.06-1 (unrestricted)"
            )
        elif bowl_cap is not None:
            cap = bowl_cap
            by_use = self.LOT_COVERAGE_USE_CAPS.get(base_zone)
            if by_use is not None:
                land_use = attrs.get("Land_Use")
                undetermined = (
                    not land_use
                    or land_use in self._UNDETERMINED_LAND_USES
                )
                if undetermined or land_use in by_use["low_land_uses"]:
                    cap = by_use["low"]
                basis = (
                    "no dwelling type is recorded for this lot, so "
                    "the lower figure is used"
                    if undetermined
                    else f"chosen from the assessor land use "
                    f"`{land_use}`"
                )
                cap_note = (
                    f"in {base_zone} the cap depends on the dwelling "
                    f"type ({by_use['wording']}). {cap:.0%} is used "
                    f"here: {basis}. The assessor record cannot tell "
                    f"a townhouse from a single-family attached "
                    f"dwelling, so confirm the dwelling type before "
                    f"relying on the cap or the headroom"
                )
        else:
            cap_note = (
                f"district `{zone_raw}` is not in the residential "
                f"Table 21.06-1 snapshot -- no cap applied"
            )

        max_footprint_sqft: Optional[float] = None
        headroom_sqft: Optional[float] = None
        if cap is not None:
            max_footprint_sqft = lot_sqft * cap
            headroom_sqft = max_footprint_sqft - footprint_sqft

        if lot_basis_uncertain:
            max_footprint_sqft = None
            headroom_sqft = None

        note3_applies = (
            code_area == "bowl"
            and base_zone in self.LOT_COVERAGE_NOTE3_DISTRICTS
            and lot_sqft < self.NOTE3_LOT_SQFT
            and not lot_basis_uncertain
        )
        headroom_note3: Optional[float] = None
        if note3_applies:
            headroom_note3 = lot_sqft * self.NOTE3_CAP - footprint_sqft

        # Structured caveats; the italic notes appended to the rendering
        # are generated from this same list further down, so the two
        # cannot drift. Messages are plain text for structured consumers.
        caveats: List[Dict[str, Any]] = [
            {
                "code": "footprint_methodology",
                "message": (
                    "Footprint is building polygons clipped to the "
                    "parcel and unioned (shared attached-housing "
                    "polygons are not dumped whole onto one lot); areas "
                    "computed in EPSG:3338 (equal-area), never from "
                    "Web-Mercator Shape__Area."
                ),
            },
            {
                "code": "headroom_is_footprint_only",
                "message": (
                    "Headroom is the footprint envelope under the "
                    "coverage cap only. Setbacks and the ADU floor-area "
                    "cap (AMC 21.05.070D.1: greater of 900 sqft or 40% "
                    "of the principal dwelling's floor area, max 1,200 "
                    "sqft) are separate constraints -- footprint "
                    "headroom alone does not mean an ADU fits."
                ),
            },
        ]
        if note3_applies:
            caveats.append(
                {
                    "code": "note3_conditional",
                    "message": (
                        "The note-3 50% figure is conditional: it "
                        "requires the principal structure to be under "
                        "16 ft tall, which cannot be verified from GIS "
                        "data (ELEVATION on the buildings layer is "
                        "ground elevation, not height)."
                    ),
                }
            )
        if cap_note:
            caveats.append(
                {"code": "cap_source", "message": f"Cap: {cap_note}."}
            )
        if lot_basis_uncertain:
            caveats.append(
                {
                    "code": "multipart_lot_basis_uncertain",
                    "count": parcel_parts,
                    "message": (
                        f"The assessor Lot_Size is {lot_sqft:,.0f} sqft, but "
                        f"{parcel_geom_sqft:,.0f} sqft of land is mapped "
                        f"under this Parcel_ID in {parcel_parts} pieces "
                        f"(>15% apart), so the Lot_Size appears to describe "
                        f"only part of it. Coverage here is the footprint "
                        f"over ALL the mapped land, not over the Lot_Size. "
                        f"No maximum footprint or headroom is given: "
                        f"whether the pieces form one lot or several, which "
                        f"decides what the coverage cap applies to, cannot "
                        f"be told from this record. Check the plat."
                    ),
                }
            )
        elif lot_sqft > 0 and abs(parcel_geom_sqft - lot_sqft) > (
            0.15 * lot_sqft
        ):
            caveats.append(
                {
                    "code": "lot_area_disagreement",
                    "message": (
                        f"The mapped parcel polygon measures "
                        f"{parcel_geom_sqft:,.0f} sqft vs the assessor "
                        f"Lot_Size of {lot_sqft:,.0f} sqft (>15% apart). "
                        f"Coverage uses the assessor figure; treat "
                        f"results with care."
                    ),
                }
            )
        category = attrs.get("GIS_Category")
        if category and category != "Parcel":
            caveats.append(
                {
                    "code": "economic_record",
                    "message": (
                        f"The assessor lists this property under "
                        f"GIS_Category '{category}', not 'Parcel'. No "
                        f"separate Parcel record is mapped on this land, "
                        f"so this record is measured as the lot, with its "
                        f"own Lot_Size and polygon. A query filtered to "
                        f"GIS_Category='Parcel' will not return it."
                    ),
                }
            )
        if parcel_parts > 1:
            caveats.append(
                {
                    "code": "multipart_parcel",
                    "count": parcel_parts,
                    "message": (
                        f"This parcel is mapped as {parcel_parts} separate "
                        f"polygons under one Parcel_ID. All of them are "
                        f"measured together; the figures are for the "
                        f"parcel as a whole, not for any one piece."
                    ),
                }
            )
        if len(features) >= self.FOOTPRINT_PARCEL_ROW_LIMIT:
            caveats.append(
                {
                    "code": "parcel_parts_cap_reached",
                    "limit": self.FOOTPRINT_PARCEL_ROW_LIMIT,
                    "message": (
                        f"Hit the {self.FOOTPRINT_PARCEL_ROW_LIMIT}-row cap "
                        f"on polygons for this parcel; some of its land "
                        f"may be missing, so the footprint may be "
                        f"undercounted."
                    ),
                }
            )
        if len(bldg_feats) >= self.FOOTPRINT_BUILDING_LIMIT:
            caveats.append(
                {
                    "code": "building_cap_reached",
                    "limit": self.FOOTPRINT_BUILDING_LIMIT,
                    "message": (
                        f"Hit the {self.FOOTPRINT_BUILDING_LIMIT}-building "
                        f"fetch cap; the footprint may be undercounted."
                    ),
                }
            )

        payload: Dict[str, Any] = {
            "parcel_id": canonical_id,
            "address": addr,
            "zoning_district": zone_raw,
            "zoning_district_base": base_zone,
            "land_use": attrs.get("Land_Use"),
            "total_living_units": attrs.get("Total_Living_Units"),
            "lot_size_sqft": round(lot_sqft),
            "existing_footprint_sqft": round(footprint_sqft),
            # Both are PERCENTAGES (42.0 = 42%), as coverage_pct is in
            # coverage_by_polygon. They used to be ratios (0.42) under
            # the same name, so a figure carried from one tool to the
            # other was off by a factor of 100.
            "coverage_pct": round(coverage * 100.0, 1),
            "district_max_coverage_pct": (
                round(cap * 100.0, 1) if cap is not None else None
            ),
            "max_footprint_sqft": (
                round(max_footprint_sqft)
                if max_footprint_sqft is not None
                else None
            ),
            "adu_footprint_headroom_sqft": (
                round(headroom_sqft) if headroom_sqft is not None else None
            ),
            "building_count": building_count,
            "buildings_intersecting": len(bldg_feats),
        }
        if category and category != "Parcel":
            payload["gis_category"] = category
        if parcel_parts > 1:
            payload["parcel_parts"] = parcel_parts
            payload["mapped_area_sqft"] = round(parcel_geom_sqft)
            payload["coverage_basis"] = (
                "mapped_area" if lot_basis_uncertain else "assessor_lot_size"
            )
        if note3_applies:
            payload["headroom_if_note3_50pct"] = round(headroom_note3)
            payload["note3_conditional"] = (
                "requires principal structure < 16 ft; "
                "lot < 10,000 sqft"
            )
        if cap_note:
            payload["cap_source"] = cap_note

        lines = [
            f"## Lot coverage: parcel `{canonical_id}` ({addr})",
            f"**Zoning:** {zone_raw}  |  "
            f"**Land use:** {attrs.get('Land_Use')}  |  "
            f"**Living units:** {attrs.get('Total_Living_Units')}",
            f"**Lot size (assessor):** {lot_sqft:,.0f} sqft",
            f"**Building footprint on lot (clipped):** "
            f"{footprint_sqft:,.0f} sqft across {building_count} "
            f"building(s)",
            (
                f"**Land mapped under this Parcel_ID:** "
                f"{parcel_geom_sqft:,.0f} sqft in {parcel_parts} pieces"
                if parcel_parts > 1
                else None
            ),
            f"**Coverage:** {coverage:.1%} of "
            + (
                "the mapped land (all pieces)"
                if lot_basis_uncertain
                else "lot"
            )
            + (
                f"  |  **District cap:** {cap:.0%} "
                f"(AMC Table 21.06-1)"
                if cap is not None
                else "  |  **District cap:** n/a"
            ),
        ]
        lines = [line for line in lines if line is not None]
        if max_footprint_sqft is not None:
            lines.append(
                f"**Max footprint at cap:** "
                f"{max_footprint_sqft:,.0f} sqft  |  "
                f"**Footprint headroom:** {headroom_sqft:,.0f} sqft"
            )
        if note3_applies:
            lines.append(
                f"**Conditional (note 3):** on lots < 10,000 sqft the "
                f"cap rises to {self.NOTE3_CAP:.0%} IF the principal "
                f"structure is < 16 ft tall -> headroom would be "
                f"{headroom_note3:,.0f} sqft"
            )
        datalet = attrs.get("Parcel_ID_URL")
        if datalet:
            lines.append(f"**Assessor record:** {datalet}")
        lines += [
            "",
            "```json",
            json.dumps(payload, indent=1),
            "```",
            "",
        ]
        lines.extend(f"_{c['message']}_" for c in caveats)
        return "\n".join(lines), {
            "query": {"parcel_id": parcel_id},
            "result": payload,
            "caveats": caveats,
        }
    # ── find_address: street address -> point, districts, parcel ─────────
    #
    # The commonest thing Claude.ai users did with this server in
    # November 2026 was turn street addresses into community councils:
    # about 100 addresses in one session, by hand-built WHERE clauses on
    # the address layer (one hit the 2,000-character limit), with misses
    # on anything the layer spells differently. Every address point
    # already carries its council, Assembly district, legislative
    # districts and parcel number, so one call answers all of it.

    ADDRESS_MAX = 50
    # Characters in one address or intersection entry. The longest
    # address MOA publishes is under 60; a longer entry is not one, and
    # nothing should parse 50 KB of it.
    ENTRY_MAX_CHARS = 200

    @classmethod
    def _clip_long_entries(
        cls, entries: List[str]
    ) -> Tuple[List[str], set]:
        """The entries with any over ENTRY_MAX_CHARS cut to their first
        40 characters, and the positions of those. An entry that long is
        answered as unreadable without being parsed or echoed whole; the
        other entries of the call are answered as usual."""
        long = {
            i for i, e in enumerate(entries) if len(e) > cls.ENTRY_MAX_CHARS
        }
        return (
            [e[:40] + "..." if i in long else e for i, e in enumerate(entries)],
            long,
        )

    @classmethod
    def _too_long_note(cls, what: str) -> str:
        return (
            f"Longer than {cls.ENTRY_MAX_CHARS} characters, so not read "
            f"as {what}. Give one per entry."
        )

    # Clauses per upstream request, at most. A clause runs from ~60 to
    # ~300 characters (the nearest-number one), so _address_fetch also
    # packs them by length.
    ADDRESS_CHUNK = 10
    # Its own figure, not WhereValidator's limit: these requests were
    # sized and timed at 1,900 characters.
    ADDRESS_WHERE_MAX = 1900
    # House numbers per request in the second pass, which reads every
    # address point with a number. One number has ~250 points (1,215
    # for five, measured 2026-12-07), so four stay under the row limit;
    # fifty in one request always hit it and were re-asked in halves.
    ADDRESS_NUMBERS_PER_REQUEST = 4
    ADDRESS_CONCURRENCY = 4
    ADDRESS_ROW_LIMIT = 2000
    # How far either side of a house number to look for the nearest
    # address points when the number itself is not one.
    ADDRESS_NEAR_SPAN = 300
    ADDRESS_FIELDS = (
        "FULL_ADDRESS",
        "HOUSE_NUMBER",
        "PREFIX_DIRECTIONAL",
        "STREET_NAME",
        "STREET_TYPE",
        "SUFFIX_DIRECTIONAL",
        "UNIT_TYPE",
        "UNIT_ID",
        "ZIPCODE",
        "PARCEL_NUM_FORMATTED",
        "STATUS",
        "Council",
        "Assembly_Section",
        "District",
        "Senate",
        "GRIDNUM",
        "GENERAL_AREA",
    )

    @staticmethod
    def _sql_list(values: List[str]) -> str:
        return ",".join("'" + v.replace("'", "''") + "'" for v in values)

    async def _address_rows(self, layer_url: str, where: str) -> Dict[str, Any]:
        data = await self._request_json_with_retry(
            f"{layer_url}/query",
            method="post",
            data={
                "f": "json",
                "where": WhereValidator.validate(where),
                "outFields": ",".join(self.ADDRESS_FIELDS),
                "returnGeometry": "true",
                "outSR": "4326",
                # The building's own point (blank unit) sorts first, so a
                # tower with more units than the row limit keeps it.
                "orderByFields": "HOUSE_NUMBER,UNIT_ID",
                "resultRecordCount": str(self.ADDRESS_ROW_LIMIT),
            },
        )
        rows = []
        for f in data.get("features") or []:
            row = dict(f.get("attributes") or {})
            geom = f.get("geometry") or {}
            row["__lon__"], row["__lat__"] = geom.get("x"), geom.get("y")
            rows.append(row)
        return {
            "rows": rows,
            "cut": bool(data.get("exceededTransferLimit"))
            or len(rows) >= self.ADDRESS_ROW_LIMIT,
        }

    async def _address_fetch(
        self,
        layer_url: str,
        clauses: List[str],
        per_request: Optional[int] = None,
        cut: Optional[List[str]] = None,
    ) -> List[Dict[str, Any]]:
        """Rows for OR-ed clauses, a chunk at a time, a few chunks at
        once; a chunk cut at the row limit (apartment towers) is split
        and asked again.

        A chunk holds as many clauses as fit the WHERE length limit and
        ``per_request``. A single clause over the length limit (an
        absurdly long input) is left out: its address then reads as not
        found, where sending it would fail the call for every other
        address too. A single clause that is itself cut at the row
        limit cannot be split: its rows are used and the clause is
        appended to ``cut`` so the caller can say the answer is partial.
        """
        per_request = per_request or self.ADDRESS_CHUNK
        chunks: List[List[str]] = []
        size = 0
        for c in clauses:
            if len(c) > self.ADDRESS_WHERE_MAX:
                continue
            if (
                not chunks
                or len(chunks[-1]) >= per_request
                or size + len(c) + 4 > self.ADDRESS_WHERE_MAX
            ):
                chunks.append([])
                size = 0
            chunks[-1].append(c)
            size += len(c) + 4

        sem = asyncio.Semaphore(self.ADDRESS_CONCURRENCY)

        async def ask(chunk: List[str]) -> List[Dict[str, Any]]:
            self._check_budget()
            async with sem:
                got = await self._address_rows(layer_url, " OR ".join(chunk))
            if not got["cut"]:
                return got["rows"]
            if len(chunk) == 1:
                if cut is not None:
                    cut.append(chunk[0])
                return got["rows"]
            half = len(chunk) // 2
            parts = await asyncio.gather(ask(chunk[:half]), ask(chunk[half:]))
            return parts[0] + parts[1]

        rows: List[Dict[str, Any]] = []
        for part in await asyncio.gather(*(ask(c) for c in chunks)):
            rows.extend(part)
        return rows

    STREET_RANGE_FIELDS = (
        "Street_Label",
        "STREET_NAME",
        "Street_Prefix_Direction_Abbv",
        "Street_Suffix_Abbv",
        "COMMUNITY",
        "LEFT_ADDRESS_NUM_FROM",
        "LEFT_ADDRESS_NUM_TO",
        "RIGHT_ADDRESS_NUM_FROM",
        "RIGHT_ADDRESS_NUM_TO",
    )

    # Seconds the street-range look may take in all (see below).
    STREET_RANGE_TIMEOUT_S = 6.0

    async def _street_range_points(
        self, wanted: Dict[int, Any]
    ) -> Optional[Dict[int, Dict[str, Any]]]:
        """For each parsed address, the point on the street centreline
        where a segment's address range holds its house number:
        ``{index: {"lon", "lat", "street", "range"}}``.

        A segment counts only when it agrees with a reading of the
        address in name AND in whatever direction and street type the
        address gives: Birch Ln is not Birch Rd, N Bliss St is not
        Bliss St. When the segments that fit belong to more than one
        street (E and W Harvard Ave for "220 Harvard Ave", or the same
        street name in two communities) the entry is
        ``{"ambiguous": [labels]}`` instead of a point.

        Best-effort: an address no range holds, or a failed request, is
        left out. None when the look ran past STREET_RANGE_TIMEOUT_S, so
        the caller can say the ranges were not read."""
        wanted = {
            i: p for i, p in wanted.items() if (p.house_number or 0) > 0
        }
        if not wanted:
            return {}

        def clause(p: Any) -> str:
            n = p.house_number
            sides = " OR ".join(
                f"({side}_FROM <= {n} AND {side}_TO >= {n}) OR "
                f"({side}_FROM >= {n} AND {side}_TO <= {n})"
                for side in ("LEFT_ADDRESS_NUM", "RIGHT_ADDRESS_NUM")
            )
            return (
                f"(STREET_NAME IN ({self._sql_list(p.names)}) "
                f"AND ({sides}))"
            )

        clauses = list(dict.fromkeys(clause(p) for p in wanted.values()))
        try:
            self._check_budget()
            layer_url = await self._resolve_layer_url(
                self.plugin_config.streets_item_id
            )
            sem = asyncio.Semaphore(self.ADDRESS_CONCURRENCY)

            async def ask(chunk: List[str]) -> List[Dict[str, Any]]:
                async with sem:
                    data = await self._request_json_with_retry(
                        f"{layer_url}/query",
                        method="post",
                        data={
                            "f": "json",
                            "where": WhereValidator.validate(
                                " OR ".join(chunk)
                            ),
                            "outFields": ",".join(self.STREET_RANGE_FIELDS),
                            "returnGeometry": "true",
                            "outSR": "4326",
                            "resultRecordCount": "1000",
                        },
                    )
                return data.get("features") or []

            # A handful of clauses per request keeps each WHERE short;
            # the requests run a few at a time. The whole look is
            # capped: it only adds an approximate point, and one slow
            # answer from the street layer (13.6 s, 2026-12-16) held a
            # two-address call for 14 s.
            parts = await asyncio.wait_for(
                asyncio.gather(
                    *(
                        ask(clauses[start : start + 6])
                        for start in range(0, len(clauses), 6)
                    )
                ),
                timeout=self.STREET_RANGE_TIMEOUT_S,
            )
            features: List[Dict[str, Any]] = [f for part in parts for f in part]
        except UpstreamTimeoutError:
            raise
        except asyncio.TimeoutError:
            logger.info("find_address street-range lookup timed out")
            return None
        except Exception as exc:
            logger.info(
                "find_address street-range lookup failed: %s",
                type(exc).__name__,
            )
            return {}

        def text(value: Any) -> str:
            return str(value or "").strip().upper()

        def fits(p: Any, a: Dict[str, Any]) -> bool:
            # The street layer stores names in mixed case ("Harvard")
            # and matches them without regard to case; the address
            # layer, and so a reading, is upper case.
            name = text(a.get("STREET_NAME"))
            direction = text(a.get("Street_Prefix_Direction_Abbv"))
            street_type = text(a.get("Street_Suffix_Abbv"))
            return any(
                r.name.upper() == name
                and (not r.direction or r.direction.upper() == direction)
                and (
                    not r.street_type
                    or r.street_type.upper() == street_type
                )
                for r in p.readings
            )

        found: Dict[int, Dict[str, Any]] = {}
        for i, p in wanted.items():
            n = p.house_number
            # {(street label, community): (rank, point record)}
            streets: Dict[Tuple[str, str], Tuple[int, Dict[str, Any]]] = {}
            for f in features:
                a = f.get("attributes") or {}
                if not fits(p, a):
                    continue
                label = str(a.get("Street_Label") or a.get("STREET_NAME"))
                key = (label, text(a.get("COMMUNITY")))
                paths = (f.get("geometry") or {}).get("paths")
                for side in ("LEFT_ADDRESS_NUM", "RIGHT_ADDRESS_NUM"):
                    first = a.get(f"{side}_FROM")
                    last = a.get(f"{side}_TO")
                    point = point_on_range(paths, first, last, n)
                    if point is None:
                        continue
                    # Odd and even numbers are on opposite sides: the
                    # side whose range has this number's parity wins.
                    rank = 0 if int(first) % 2 == n % 2 else 1
                    if key not in streets or rank < streets[key][0]:
                        streets[key] = (
                            rank,
                            {
                                "lon": round(point[0], 6),
                                "lat": round(point[1], 6),
                                "street": label,
                                "range": (
                                    f"{int(min(first, last))}-"
                                    f"{int(max(first, last))}"
                                ),
                            },
                        )
            if len(streets) == 1:
                found[i] = next(iter(streets.values()))[1]
            elif streets:
                found[i] = {
                    "ambiguous": sorted(
                        f"{n} {label}"
                        + (f" ({community.title()})" if community else "")
                        for label, community in streets
                    )
                }
        return found

    def _address_record(
        self, raw: str, match: Any, parsed: Any
    ) -> Dict[str, Any]:
        record: Dict[str, Any] = {"input": raw, "status": match.status}
        row = match.row
        if row is not None:
            record.update(
                {
                    "address": row.get("FULL_ADDRESS"),
                    "lon": row.get("__lon__"),
                    "lat": row.get("__lat__"),
                    "community_council": row.get("Council") or None,
                    "assembly_district": row.get("Assembly_Section"),
                    "house_district": row.get("District"),
                    "senate_district": row.get("Senate") or None,
                    "zip": row.get("ZIPCODE"),
                    "parcel_id": row.get("PARCEL_NUM_FORMATTED") or None,
                    "grid": row.get("GRIDNUM") or None,
                    "area": row.get("GENERAL_AREA") or None,
                    "unit_records": match.unit_count,
                }
            )
            if row.get("STATUS") and row.get("STATUS") != "A":
                match.notes.append(
                    f"Address status is '{row.get('STATUS')}', not "
                    f"active ('A')."
                )
        if match.candidates:
            record["candidates"] = match.candidates
        if match.notes:
            record["note"] = " ".join(match.notes)
        return record

    async def _find_address(
        self, args: Dict[str, Any]
    ) -> Tuple[str, Dict[str, Any]]:
        raw_list = args.get("addresses")
        if isinstance(raw_list, str):
            raw_list = [a for a in re.split(r"[\n;]+", raw_list)]
        if raw_list is None and args.get("address"):
            raw_list = [args.get("address")]
        addresses = [
            str(a).strip()
            for a in (raw_list or [])
            if a is not None and str(a).strip()
        ]
        if not addresses:
            raise ToolInputError(
                "addresses is required: a list of street addresses, e.g. "
                "['632 W 6th Ave', '4700 Elmore Rd']."
            )
        if len(addresses) > self.ADDRESS_MAX:
            raise ToolInputError(
                f"At most {self.ADDRESS_MAX} addresses per call "
                f"(got {len(addresses)}). Split the list."
            )
        addresses, too_long = self._clip_long_entries(addresses)

        cross_streets = args.get("cross_streets", False)
        if not isinstance(cross_streets, bool):
            raise ToolInputError(
                f"cross_streets must be true or false (got {cross_streets!r})"
            )

        item_id = self.plugin_config.addresses_item_id
        layer_url = await self._resolve_layer_url(item_id)
        parsed = [
            ParsedAddress(raw=a, problem="too_long")
            if i in too_long
            else parse_address(a)
            for i, a in enumerate(addresses)
        ]
        usable = [p for p in parsed if not p.problem]

        def clause(p: Any) -> str:
            return (
                f"(HOUSE_NUMBER = {p.house_number} AND STREET_NAME IN "
                f"({self._sql_list(p.names)}))"
            )

        rows = await self._address_fetch(
            layer_url, list(dict.fromkeys(clause(p) for p in usable))
        )
        matches: Dict[int, Any] = {}
        for i, p in enumerate(parsed):
            if not p.problem:
                matches[i] = match_rows(p, rows)

        # Second look for the misses: every street with that house number
        # (spelling: OMALLEY / O'MALLEY, MT / MOUNT, a typo), then the
        # nearest numbers on the street asked for.
        missed = [i for i, m in matches.items() if m.status == "not_found"]
        cut_clauses: List[str] = []
        out_of_time = False
        approximate: Dict[int, Dict[str, Any]] = {}
        if missed:
            # The exact matches above are the answer for most addresses;
            # running out of time here must not throw them away.
            try:
                numbers = sorted({parsed[i].house_number for i in missed})
                by_number = await self._address_fetch(
                    layer_url,
                    [f"HOUSE_NUMBER = {n}" for n in numbers],
                    per_request=self.ADDRESS_NUMBERS_PER_REQUEST,
                    cut=cut_clauses,
                )
                still: List[int] = []
                for i in missed:
                    p = parsed[i]
                    m = match_rows(p, by_number, is_loose=True)
                    if (
                        m.status == "not_found"
                        and f"HOUSE_NUMBER = {p.house_number}" in cut_clauses
                    ):
                        m.notes.append(
                            f"More than {self.ADDRESS_ROW_LIMIT:,} address "
                            f"points have this house number and not all "
                            f"were read, so a differently spelled street "
                            f"may have been missed."
                        )
                    if m.status == "not_found" and not m.candidates:
                        m.candidates = close_streets(p, by_number)
                        if m.candidates:
                            m.notes.append(
                                "No address point on a street of that "
                                "name has this number. Streets with "
                                "similar names that do are in candidates."
                            )
                        else:
                            still.append(i)
                    matches[i] = m
                # A number with no address point is often a vacant
                # block. The street layer's address ranges still say
                # where along the street it falls -- for every address
                # still not found, including one that was offered
                # similar street names above (36TH is "similar" to 26TH
                # and 136TH, which used to end the search there).
                # Which addresses those are is known already: the look
                # for nearby numbers below only adds candidates. So the
                # two run together; one after the other they cost a
                # miss 0.1-0.35 s more (December 2026).
                unplaced = [
                    i for i in missed if matches[i].status == "not_found"
                ]

                async def street_ranges() -> Optional[
                    Dict[int, Dict[str, Any]]
                ]:
                    try:
                        return await self._street_range_points(
                            {i: parsed[i] for i in unplaced}
                        )
                    except UpstreamTimeoutError:
                        # The address-point search is finished; only
                        # this extra look ran out of time.
                        return None

                range_task = asyncio.ensure_future(street_ranges())
                try:
                    if still:
                        def near_clause(p: Any) -> str:
                            names = " OR ".join(
                                [f"STREET_NAME IN ({self._sql_list(p.names)})"]
                                + [
                                    f"STREET_NAME LIKE '{pattern}'"
                                    for pattern in dict.fromkeys(
                                        like_pattern(n) for n in p.names[:2]
                                    )
                                    if pattern
                                ]
                            )
                            return (
                                f"(({names}) AND HOUSE_NUMBER BETWEEN "
                                f"{max(p.house_number - self.ADDRESS_NEAR_SPAN, 0)}"
                                f" AND {p.house_number + self.ADDRESS_NEAR_SPAN} "
                                f"AND (UNIT_ID = '' OR UNIT_ID IS NULL))"
                            )

                        near = await self._address_fetch(
                            layer_url, [near_clause(parsed[i]) for i in still]
                        )
                        for i in still:
                            # `near` holds the rows for every address of the
                            # batch: keep those near THIS number, or another
                            # address on the same street lends its
                            # neighbours ("241 N C St" for 10500 C St).
                            number = parsed[i].house_number or 0
                            matches[i].candidates = nearest_numbers(
                                parsed[i],
                                [
                                    r
                                    for r in near
                                    if isinstance(r.get("HOUSE_NUMBER"), int)
                                    and abs(r["HOUSE_NUMBER"] - number)
                                    <= self.ADDRESS_NEAR_SPAN
                                ],
                            )

                    placed = await range_task
                except BaseException:
                    range_task.cancel()
                    raise
                ranges_unread = placed is None and bool(unplaced)
                for i in unplaced:
                    m = matches[i]
                    spot = (placed or {}).get(i)
                    if ranges_unread:
                        m.notes.append(
                            "The street layer did not answer in time, so "
                            "where this number falls along the street "
                            "was not looked up. Repeat this address on "
                            "its own for an approximate point."
                        )
                    elif spot and "ambiguous" in spot:
                        m.notes.append(
                            "No address point has this number. The "
                            "street layer has it on more than one "
                            "street (" + "; ".join(spot["ambiguous"])
                            + "): give the direction (E/W/N/S) and "
                            "street type to say which."
                        )
                    elif spot:
                        approximate[i] = spot
                        m.notes.append(
                            "No address point has this number, but "
                            f"the address range of {spot['street']} "
                            f"({spot['range']}) holds it: `approximate` "
                            "is a point on the street centreline "
                            "there. Use it for what is NEAR the "
                            "place (spatial_query_point with a "
                            "distance). It is not a property, so "
                            "it has no parcel, and a boundary that "
                            "follows the street may fall on either "
                            "side of it."
                            + (
                                " Other possibilities are in candidates."
                                if m.candidates
                                else ""
                            )
                        )
                    elif i in still and not ranges_unread:
                        m.notes.append(
                            "The street exists but has no address point with "
                            "this number; the nearest numbers are in "
                            "candidates."
                            if m.candidates
                            else "No street of this name has an address "
                            f"point within {self.ADDRESS_NEAR_SPAN} of this "
                            "number, and no street segment's address range "
                            "holds it. Check the street name with "
                            "get_distinct_values on STREET_NAME (bare name, "
                            "upper case, no AVE/ST)."
                        )

            except UpstreamTimeoutError:
                out_of_time = True
                for i in missed:
                    m = matches[i]
                    if m.status == "not_found" and not m.candidates:
                        m.notes.append(
                            "Not fully checked: the call ran out of time "
                            "before the wider search for this address "
                            "finished. Repeat it with fewer addresses."
                        )

        problems = {
            "empty": "Empty address.",
            "no_house_number": (
                "No house number: an address point is looked up by its "
                "number and street, e.g. '632 W 6th Ave'. For a place "
                "name or an intersection there is nothing to match."
            ),
            "no_street": "No street name after the house number.",
            "too_long": self._too_long_note("an address"),
        }
        records: List[Dict[str, Any]] = []
        for i, raw in enumerate(addresses):
            if parsed[i].problem:
                records.append(
                    {
                        "input": raw,
                        "status": "unreadable",
                        "note": problems[parsed[i].problem],
                    }
                )
            else:
                record = self._address_record(raw, matches[i], parsed[i])
                if i in approximate and record["status"] == "not_found":
                    record["approximate"] = approximate[i]
                records.append(record)

        counts = {
            s: sum(1 for r in records if r["status"] == s)
            for s in ("matched", "ambiguous", "not_found", "unreadable")
        }
        caveats: List[Dict[str, Any]] = []
        if cross_streets:
            cross_caveat = await self._add_cross_streets(records)
            if cross_caveat:
                caveats.append(cross_caveat)
        if counts["matched"] < len(records):
            caveats.append(
                {
                    "code": "addresses_unresolved",
                    "count": len(records) - counts["matched"],
                    "message": (
                        f"{len(records) - counts['matched']} of "
                        f"{len(records)} address(es) did not resolve to "
                        f"one address point; see each row's status, note "
                        f"and candidates. Do not report a district for "
                        f"those."
                    ),
                }
            )
        if out_of_time:
            caveats.append(
                {
                    "code": "search_incomplete",
                    "count": counts["not_found"],
                    "message": (
                        "The call ran out of time while looking for "
                        "other spellings and nearby numbers for the "
                        "addresses that did not match exactly. Matched "
                        "rows are complete; repeat the not_found ones in "
                        "a smaller batch before treating them as absent."
                    ),
                }
            )
        reloading = await self._reload_caveat(
            layer_url, empty=counts["not_found"] > 0
        )
        if reloading:
            caveats.insert(0, reloading)
        structured = {
            "query": {"addresses": addresses},
            "summary": {"requested": len(records), **counts},
            "rows": records,
            "caveats": caveats,
        }

        lines = [
            f"## Address lookup: {counts['matched']} of {len(records)} "
            f"matched",
            f"**Layer:** Addresses_Hosted (`{item_id}`), the "
            f"Municipality's address points.",
        ]
        lines.extend(f"**NOTE:** {c['message']}" for c in caveats)
        lines.append("")
        for r in records:
            if r["status"] == "matched":
                lines.append(f"### {r['input']} -> {r['address']}")
                lines.append(
                    f"  point (lon, lat): {r['lon']:.6f}, {r['lat']:.6f}"
                    if isinstance(r["lon"], (int, float))
                    and isinstance(r["lat"], (int, float))
                    else "  point: not recorded"
                )
                lines.append(
                    f"  community council: {r['community_council']}  |  "
                    f"Assembly district: {r['assembly_district']}  |  "
                    f"state house district: {r['house_district']}  |  "
                    f"state senate district: {r['senate_district']}"
                )
                lines.append(
                    f"  parcel: {r['parcel_id']}  |  ZIP: {r['zip']}  |  "
                    f"grid: {r['grid']}  |  area: {r['area']}"
                )
            else:
                lines.append(f"### {r['input']} -> {r['status'].upper()}")
            if r.get("approximate"):
                a = r["approximate"]
                lines.append(
                    f"  approximate point (lon, lat): {a['lon']:.6f}, "
                    f"{a['lat']:.6f} -- on the centreline of "
                    f"{a['street']}, address range {a['range']}"
                )
            if r.get("cross_streets"):
                lines.append(
                    "  nearest intersections: "
                    + "; ".join(
                        " & ".join(c["streets"]) + f" ({c['distance_m']} m)"
                        for c in r["cross_streets"]
                    )
                )
            if r.get("candidates"):
                lines.append(
                    "  candidates: " + "; ".join(r["candidates"])
                )
            if r.get("note"):
                lines.append(f"  note: {r['note']}")
            lines.append("")
        lines.append(
            "_For any other boundary at a matched address (zoning, "
            "service area, school attendance area), pass its lon/lat to "
            "spatial_query_point. parcel_id works in find_parcel and "
            "footprint_for_parcel, and in the Anchorage Parcels server "
            "for ownership and value._"
        )
        return "\n".join(lines), structured

    # ── Street intersections ─────────────────────────────────────────

    INTERSECTION_MAX = 25
    # A second look names at most this many stored labels per street.
    INTERSECTION_LABELS_MAX = 40
    # find_address cross_streets: how far from an address to look, and
    # how many addresses share one request (one multipoint query).
    CROSS_STREETS_WITHIN_M = 250.0
    CROSS_STREETS_PER_REQUEST = 10
    INTERSECTION_FIELDS = STREET_FIELDS + (
        "Community_Council",
        "IntersectionID",
    )

    async def _intersection_query(
        self, layer_url: str, extra: Dict[str, Any]
    ) -> List[Dict[str, Any]]:
        data = await self._request_json_with_retry(
            f"{layer_url}/query",
            method="post",
            data={
                "f": "json",
                "outFields": ",".join(self.INTERSECTION_FIELDS),
                "returnGeometry": "true",
                "outSR": "4326",
                "resultRecordCount": "2000",
                **extra,
            },
        )
        return data.get("features") or []

    async def _intersection_second_look(
        self,
        layer_url: str,
        first: List[Any],
        second: List[Any],
        names: Tuple[str, str],
    ) -> Tuple[List[Dict[str, Any]], bool, str]:
        """For two streets no intersection point has both of: look
        each name up on its own, so the answer can say WHICH name is
        not on file, and find the pair again by the labels as stored
        when a name was only written differently ("DeArmoun" for "De
        Armoun Rd"). Returns (places, partial, note).

        Sessions that got the old "they may not meet, or one name may
        be spelled differently" made up to five more calls to tell the
        two apart (log review 2026-12-29)."""

        async def labels(readings: List[Any]) -> List[Dict[str, Any]]:
            self._check_budget()
            return await self._intersection_query(
                layer_url,
                {
                    "where": WhereValidator.validate(
                        loose_label_clause(search_names(readings)[0])
                    ),
                    "outFields": ",".join(STREET_FIELDS),
                    "returnGeometry": "false",
                    "returnDistinctValues": "true",
                },
            )

        found_a, found_b = await asyncio.gather(
            labels(first), labels(second)
        )
        on_file = [labels_for(first, found_a), labels_for(second, found_b)]
        if all(on_file):
            where = (
                in_labels_clause(on_file[0][: self.INTERSECTION_LABELS_MAX])
                + " AND "
                + in_labels_clause(on_file[1][: self.INTERSECTION_LABELS_MAX])
            )
            self._check_budget()
            features = await self._intersection_query(
                layer_url, {"where": WhereValidator.validate(where)}
            )
            places, partial = match_intersections(first, second, features)
            if places:
                return places, partial, ""
            # A direction the street does not have where the two meet
            # ("W Dimond Blvd & Old Seward Hwy": it is E Dimond Blvd
            # there, log review 2026-12-30). Look again with the
            # directions left out, and say which street was found.
            bare = [without_direction(first), without_direction(second)]
            if bare != [first, second]:
                any_way = [
                    labels_for(bare[0], found_a),
                    labels_for(bare[1], found_b),
                ]
                if any_way != on_file and all(any_way):
                    where = (
                        in_labels_clause(
                            any_way[0][: self.INTERSECTION_LABELS_MAX]
                        )
                        + " AND "
                        + in_labels_clause(
                            any_way[1][: self.INTERSECTION_LABELS_MAX]
                        )
                    )
                    self._check_budget()
                    features = await self._intersection_query(
                        layer_url, {"where": WhereValidator.validate(where)}
                    )
                    places, partial = match_intersections(
                        bare[0], bare[1], features
                    )
                    if places:
                        return places, partial, (
                            f"{names[0]} and {names[1]} do not meet as "
                            f"written. Shown is where streets of those "
                            f"names with another direction (E/W/N/S) "
                            f"meet; see each place's streets and check "
                            f"that this is the intersection meant."
                        )
            shown = [
                ", ".join(labs[:3]) + (" ..." if len(labs) > 3 else "")
                for labs in on_file
            ]
            return [], False, (
                f"Both streets are on file ({names[0]}: {shown[0]}; "
                f"{names[1]}: {shown[1]}) but no intersection point has "
                f"both, so they do not meet on this layer. To place one, use "
                f"find_address with an address on it, or find_intersection "
                f"with another cross street."
            )
        parts: List[str] = []
        for name, readings, labs in zip(names, (first, second), on_file):
            if labs:
                continue
            # Names that start the same way, to offer the near ones.
            head = re.sub(
                r"[^A-Z0-9]", "", search_names(readings)[0].upper()
            )[:3]
            near: List[str] = []
            if len(head) == 3:
                try:
                    self._check_budget()
                    near = close_labels(
                        search_names(readings)[0],
                        await self._intersection_query(
                            layer_url,
                            {
                                "where": WhereValidator.validate(
                                    label_clause(head)
                                ),
                                "outFields": ",".join(STREET_FIELDS),
                                "returnGeometry": "false",
                                "returnDistinctValues": "true",
                            },
                        ),
                    )
                except UpstreamTimeoutError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    logger.info(
                        "find_intersection near-name look failed: %s",
                        type(exc).__name__,
                    )
            parts.append(
                f"No intersection point is on a street named {name}"
                + (
                    f" (names like it: {', '.join(near)})."
                    if near
                    else "."
                )
            )
        known = [
            f"{name} is on file ({', '.join(labs[:3])})"
            for name, labs in zip(names, on_file)
            if labs
        ]
        if known:
            parts.append(known[0] + ".")
        parts.append(
            "Correct the name and repeat; get_distinct_values on Street1 "
            f"of this layer (`{self.plugin_config.intersections_item_id}`, "
            "like='<part of the name>') lists the names as stored."
        )
        return [], False, " ".join(parts)

    async def _add_cross_streets(
        self, records: List[Dict[str, Any]]
    ) -> Optional[Dict[str, Any]]:
        """Put the nearest intersections on every located row (matched,
        or not found with an approximate point). Returns a caveat when
        the lookup failed, else None. One multipoint query, buffered
        server-side, per CROSS_STREETS_PER_REQUEST addresses."""
        located: List[Tuple[Dict[str, Any], Tuple[float, float]]] = []
        for r in records:
            if r["status"] == "matched" and isinstance(
                r.get("lon"), (int, float)
            ) and isinstance(r.get("lat"), (int, float)):
                located.append((r, (float(r["lon"]), float(r["lat"]))))
            elif r.get("approximate"):
                a = r["approximate"]
                located.append((r, (float(a["lon"]), float(a["lat"]))))
        if not located:
            return None
        try:
            layer_url = await self._resolve_layer_url(
                self.plugin_config.intersections_item_id
            )
            sem = asyncio.Semaphore(self.ADDRESS_CONCURRENCY)
            step = self.CROSS_STREETS_PER_REQUEST

            async def ask(group: List[Any]) -> List[Dict[str, Any]]:
                self._check_budget()
                async with sem:
                    return await self._intersection_query(
                        layer_url,
                        {
                            "where": "1=1",
                            "geometry": json.dumps(
                                {
                                    "points": [
                                        [round(x, 7), round(y, 7)]
                                        for _, (x, y) in group
                                    ],
                                    "spatialReference": {"wkid": 4326},
                                }
                            ),
                            "geometryType": "esriGeometryMultipoint",
                            "inSR": "4326",
                            "spatialRel": "esriSpatialRelIntersects",
                            "distance": f"{self.CROSS_STREETS_WITHIN_M:g}",
                            "units": "esriSRUnit_Meter",
                        },
                    )

            groups = [
                located[i : i + step] for i in range(0, len(located), step)
            ]
            parts = await asyncio.gather(*(ask(g) for g in groups))
        except UpstreamTimeoutError:
            reason = "the call ran out of time"
        except Exception as exc:
            logger.info(
                "find_address cross streets failed: %s", type(exc).__name__
            )
            reason = "the intersection layer could not be read"
        else:
            for group, features in zip(groups, parts):
                for r, point in group:
                    r["cross_streets"] = nearest_intersections(
                        point, features, self.CROSS_STREETS_WITHIN_M
                    )
            return None
        return {
            "code": "cross_streets_unavailable",
            "message": (
                f"Cross streets were not added: {reason}. The addresses "
                f"above are complete; ask again for the cross streets "
                f"of fewer addresses."
            ),
        }

    async def _find_intersection(
        self, args: Dict[str, Any]
    ) -> Tuple[str, Dict[str, Any]]:
        raw_list = args.get("intersections")
        if isinstance(raw_list, str):
            raw_list = re.split(r"[\n;]+", raw_list)
        if raw_list is None and args.get("intersection"):
            raw_list = [args.get("intersection")]
        wanted = [
            str(a).strip()
            for a in (raw_list or [])
            if a is not None and str(a).strip()
        ]
        if not wanted:
            raise ToolInputError(
                "intersections is required: a list such as "
                "['Huffman Rd & Old Seward Hwy', 'DeBarr Rd & Muldoon Rd']."
            )
        if len(wanted) > self.INTERSECTION_MAX:
            raise ToolInputError(
                f"At most {self.INTERSECTION_MAX} intersections per call "
                f"(got {len(wanted)}). Split the list."
            )
        wanted, too_long = self._clip_long_entries(wanted)
        item_id = self.plugin_config.intersections_item_id
        layer_url = await self._resolve_layer_url(item_id)

        pairs: List[Optional[Tuple[List[Any], List[Any], Tuple[str, str]]]] = []
        for i, text in enumerate(wanted):
            names = None if i in too_long else split_intersection(text)
            if not names:
                pairs.append(None)
                continue
            a, b = street_readings(names[0]), street_readings(names[1])
            pairs.append((a, b, names) if a and b else None)

        sem = asyncio.Semaphore(self.ADDRESS_CONCURRENCY)

        async def ask(a: List[Any], b: List[Any]) -> List[Dict[str, Any]]:
            # The shortest name of each street ("OLD SEWARD", not "OLD
            # SEWARD HWY"): labels are then matched in full here.
            where = (
                label_clause(search_names(a)[0])
                + " AND "
                + label_clause(search_names(b)[0])
            )
            self._check_budget()
            async with sem:
                return await self._intersection_query(
                    layer_url, {"where": WhereValidator.validate(where)}
                )

        # One pair the layer refuses must not fail the others.
        results = await asyncio.gather(
            *(ask(p[0], p[1]) for p in pairs if p), return_exceptions=True
        )
        for r in results:
            if isinstance(r, UpstreamTimeoutError):
                raise r
        # Pairs that found nothing get a second look, together.
        again: List[int] = []
        k = 0
        for i, pair in enumerate(pairs):
            if not pair:
                continue
            got = results[k]
            k += 1
            if isinstance(got, BaseException):
                continue
            if not match_intersections(pair[0], pair[1], got)[0]:
                again.append(i)

        async def look(i: int) -> Any:
            async with sem:
                return await self._intersection_second_look(
                    layer_url, pairs[i][0], pairs[i][1], pairs[i][2]
                )

        looked = await asyncio.gather(
            *(look(i) for i in again), return_exceptions=True
        )
        for r in looked:
            if isinstance(r, UpstreamTimeoutError):
                raise r
        second: Dict[int, Any] = dict(zip(again, looked))

        found = iter(results)
        failed = 0

        rows: List[Dict[str, Any]] = []
        for i, (text, pair) in enumerate(zip(wanted, pairs)):
            if pair is None:
                rows.append(
                    {
                        "input": text,
                        "status": "unreadable",
                        "note": self._too_long_note("an intersection")
                        if i in too_long
                        else (
                            "Name two streets joined by &, 'and', / or @ "
                            "('Huffman Rd & Old Seward Hwy'). For a street "
                            "address use find_address."
                        ),
                    }
                )
                continue
            a, b, names = pair
            features = next(found)
            row: Dict[str, Any] = {"input": text}
            notes: List[str] = []
            if isinstance(features, BaseException):
                failed += 1
                logger.info(
                    "find_intersection query failed: %s",
                    type(features).__name__,
                )
                row["status"] = "not_found"
                row["note"] = (
                    "Not looked up: the intersection layer refused the "
                    "query. Repeat this one on its own."
                )
                rows.append(row)
                continue
            places, partial = match_intersections(a, b, features)
            reason = ""
            if not places:
                why = second.get(i)
                if isinstance(why, BaseException) or why is None:
                    why = ([], False, (
                        f"No intersection point has both {names[0]} and "
                        f"{names[1]}. They may not meet, or one name may "
                        f"be spelled differently: check it with "
                        f"get_distinct_values on Street1 of this layer "
                        f"(`{item_id}`, like='<part of the name>')."
                    ))
                places, partial, reason = why
            if not places:
                row["status"] = "not_found"
                notes.append(reason)
            else:
                if reason:
                    notes.append(reason)
                row["status"] = "matched" if len(places) == 1 else "multiple"
                if len(places) == 1:
                    row["lon"] = places[0]["lon"]
                    row["lat"] = places[0]["lat"]
                    row["community_council"] = places[0]["community_council"]
                else:
                    notes.append(
                        f"These streets meet at {len(places)} places "
                        f"(more than {CLUSTER_NOTE_M:g} m apart); each is "
                        f"in places. Use the direction (E/W/N/S) or the "
                        f"community council to say which."
                    )
                row["places"] = places
                if partial:
                    notes.append(
                        "No street on file is named exactly as written; "
                        "these are streets whose names contain it (see "
                        "each place's streets). Check that one is the "
                        "street meant."
                    )
            if notes:
                row["note"] = " ".join(notes)
            rows.append(row)

        counts = {
            k: sum(1 for r in rows if r["status"] == k)
            for k in ("matched", "multiple", "not_found", "unreadable")
        }
        caveats: List[Dict[str, Any]] = []
        if failed:
            caveats.append(
                {
                    "code": "search_incomplete",
                    "count": failed,
                    "message": (
                        f"{failed} intersection(s) were not looked up "
                        f"because the layer refused the query; their "
                        f"rows say so. Repeat them before treating them "
                        f"as not found."
                    ),
                }
            )
        if counts["matched"] < len(rows):
            n = len(rows) - counts["matched"]
            caveats.append(
                {
                    "code": "intersections_unresolved",
                    "count": n,
                    "message": (
                        f"{n} of {len(rows)} intersection(s) did not "
                        f"resolve to one place; see each row's status "
                        f"and note."
                    ),
                }
            )
        structured = {
            "query": {"intersections": wanted},
            "summary": {"requested": len(rows), **counts},
            "rows": rows,
            "caveats": caveats,
        }
        lines = [
            f"## Intersection lookup: {counts['matched']} of {len(rows)} "
            f"matched",
            f"**Layer:** Streets_Intersections_Hosted (`{item_id}`), the "
            f"Municipality's street intersection points.",
        ]
        lines.extend(f"**NOTE:** {c['message']}" for c in caveats)
        lines.append("")
        for r in rows:
            lines.append(f"### {r['input']} -> {r['status'].upper()}")
            for place in r.get("places") or []:
                lines.append(
                    f"  point (lon, lat): {place['lon']:.6f}, "
                    f"{place['lat']:.6f}  |  community council: "
                    f"{place['community_council']}  |  streets: "
                    + ", ".join(place["streets"])
                )
            if r.get("note"):
                lines.append(f"  note: {r['note']}")
            lines.append("")
        lines.append(
            "_For what is near an intersection, pass its lon/lat to "
            "spatial_query_point with a distance; for the boundary it "
            "falls in (zoning, council), without one._"
        )
        return "\n".join(lines), structured

    CROSS_STREET_SCHEMA = {
        "type": "object",
        "required": ["streets", "distance_m", "lon", "lat"],
        "properties": {
            "streets": {"type": "array", "items": {"type": "string"}},
            "distance_m": {"type": "number", "minimum": 0},
            "lon": {"type": "number"},
            "lat": {"type": "number"},
        },
    }

    FIND_INTERSECTION_OUTPUT_SCHEMA = {
        "type": "object",
        "required": ["query", "summary", "rows", "caveats"],
        "additionalProperties": False,
        "properties": {
            "query": {
                "type": "object",
                "properties": {
                    "intersections": {
                        "type": "array",
                        "items": {"type": "string"},
                    }
                },
            },
            "summary": {
                "type": "object",
                "required": ["requested", "matched"],
                "properties": {
                    "requested": {"type": "integer", "minimum": 0},
                    "matched": {"type": "integer", "minimum": 0},
                    "multiple": {"type": "integer", "minimum": 0},
                    "not_found": {"type": "integer", "minimum": 0},
                    "unreadable": {"type": "integer", "minimum": 0},
                },
            },
            "rows": {
                "type": "array",
                "description": "One per intersection, in the order given.",
                "items": {
                    "type": "object",
                    "required": ["input", "status"],
                    "properties": {
                        "input": {"type": "string"},
                        "status": {
                            "type": "string",
                            "enum": [
                                "matched",
                                "multiple",
                                "not_found",
                                "unreadable",
                            ],
                            "description": (
                                "'multiple': the streets meet at more "
                                "than one place; all are in places."
                            ),
                        },
                        "lon": {"type": ["number", "null"]},
                        "lat": {"type": ["number", "null"]},
                        "community_council": {"type": ["string", "null"]},
                        "places": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "required": ["lon", "lat", "streets"],
                                "properties": {
                                    "lon": {"type": "number"},
                                    "lat": {"type": "number"},
                                    "streets": {
                                        "type": "array",
                                        "items": {"type": "string"},
                                    },
                                    "community_council": {
                                        "type": ["string", "null"]
                                    },
                                    "intersection_ids": {
                                        "type": "array",
                                    },
                                },
                            },
                        },
                        "note": {"type": "string"},
                    },
                },
            },
            "caveats": ArcGISHubPlugin._CAVEATS_SCHEMA,
        },
    }

    FIND_ADDRESS_OUTPUT_SCHEMA = {
        "type": "object",
        "required": ["query", "summary", "rows", "caveats"],
        "additionalProperties": False,
        "properties": {
            "query": {
                "type": "object",
                "properties": {
                    "addresses": {
                        "type": "array",
                        "items": {"type": "string"},
                    }
                },
            },
            "summary": {
                "type": "object",
                "required": ["requested", "matched"],
                "properties": {
                    "requested": {"type": "integer", "minimum": 0},
                    "matched": {"type": "integer", "minimum": 0},
                    "ambiguous": {"type": "integer", "minimum": 0},
                    "not_found": {"type": "integer", "minimum": 0},
                    "unreadable": {"type": "integer", "minimum": 0},
                },
            },
            "rows": {
                "type": "array",
                "description": "One per address, in the order given.",
                "items": {
                    "type": "object",
                    "required": ["input", "status"],
                    "properties": {
                        "input": {"type": "string"},
                        "status": {
                            "type": "string",
                            "enum": [
                                "matched",
                                "ambiguous",
                                "not_found",
                                "unreadable",
                            ],
                            "description": (
                                "Only 'matched' rows carry a location "
                                "and districts."
                            ),
                        },
                        "address": {
                            "type": ["string", "null"],
                            "description": "The address as MOA stores it.",
                        },
                        "lon": {"type": ["number", "null"]},
                        "lat": {"type": ["number", "null"]},
                        "community_council": {"type": ["string", "null"]},
                        "assembly_district": {
                            "type": ["integer", "string", "null"]
                        },
                        "house_district": {
                            "type": ["integer", "string", "null"],
                            "description": "State house district.",
                        },
                        "senate_district": {
                            "type": ["string", "null"],
                            "description": "State senate district.",
                        },
                        "zip": {"type": ["integer", "string", "null"]},
                        "parcel_id": {"type": ["string", "null"]},
                        "grid": {"type": ["string", "null"]},
                        "area": {"type": ["string", "null"]},
                        "unit_records": {
                            "type": "integer",
                            "minimum": 0,
                            "description": (
                                "Unit address points (apartments, "
                                "suites) at this street address."
                            ),
                        },
                        "candidates": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": (
                                "Near misses for a row that did not "
                                "match: other streets with this number, "
                                "or the nearest numbers on the street."
                            ),
                        },
                        "approximate": {
                            "type": "object",
                            "description": (
                                "For a not_found row whose number has "
                                "no address point: where the street "
                                "layer's address range puts it, on the "
                                "street centreline. Not a property."
                            ),
                            "required": ["lon", "lat", "street", "range"],
                            "properties": {
                                "lon": {"type": "number"},
                                "lat": {"type": "number"},
                                "street": {"type": "string"},
                                "range": {"type": "string"},
                            },
                        },
                        "cross_streets": {
                            "type": "array",
                            "description": (
                                "With cross_streets=true: the nearest "
                                "intersections to the point (or the "
                                "approximate point), nearest first."
                            ),
                            "items": CROSS_STREET_SCHEMA,
                        },
                        "note": {"type": "string"},
                    },
                },
            },
            "caveats": ArcGISHubPlugin._CAVEATS_SCHEMA,
        },
    }

    # ── Output schemas and tool registration ─────────────────────────────

    FOOTPRINT_OUTPUT_SCHEMA = {
        "type": "object",
        "required": ["query", "result", "caveats"],
        "additionalProperties": False,
        "properties": {
            "query": {
                "type": "object",
                "required": ["parcel_id"],
                "properties": {"parcel_id": {"type": "string"}},
            },
            "result": {
                "type": ["object", "null"],
                "description": (
                    "One parcel, not a table -- hence `result` rather "
                    "than `rows`. null when no parcel matched, the match "
                    "was ambiguous, or the parcel has no independent "
                    "lot; the caveat code says which."
                ),
                "properties": {
                    "parcel_id": {"type": ["string", "null"]},
                    "address": {"type": ["string", "null"]},
                    "zoning_district": {"type": ["string", "null"]},
                    "zoning_district_base": {"type": ["string", "null"]},
                    "land_use": {"type": ["string", "null"]},
                    "total_living_units": {
                        "type": ["integer", "number", "string", "null"]
                    },
                    "lot_size_sqft": {"type": "number", "minimum": 0},
                    "existing_footprint_sqft": {
                        "type": "number",
                        "minimum": 0,
                    },
                    "coverage_pct": {
                        "type": "number",
                        "minimum": 0,
                        "description": (
                            "A PERCENTAGE of the lot (42.0 = 42%), as "
                            "in coverage_by_polygon. Not capped at 100."
                        ),
                    },
                    "district_max_coverage_pct": {
                        "type": ["number", "null"],
                        "description": (
                            "The district's cap as a PERCENTAGE of the "
                            "lot (40.0 = 40%), comparable with "
                            "coverage_pct. "
                            "null when the district has no mapped "
                            "coverage cap, which also makes "
                            "max_footprint_sqft and the headroom fields "
                            "null."
                        ),
                    },
                    "max_footprint_sqft": {"type": ["number", "null"]},
                    "adu_footprint_headroom_sqft": {
                        "type": ["number", "null"],
                        "description": (
                            "May be NEGATIVE when the lot is already "
                            "over its cap."
                        ),
                    },
                    "building_count": {
                        "type": ["integer", "number", "string", "null"]
                    },
                    "buildings_intersecting": {
                        "type": "integer",
                        "minimum": 0,
                    },
                    "headroom_if_note3_50pct": {"type": "number"},
                    "note3_conditional": {"type": "string"},
                    "cap_source": {"type": "string"},
                    "gis_category": {
                        "type": "string",
                        "description": (
                            "Only when the land record is not "
                            "GIS_Category 'Parcel' (i.e. 'Economic')."
                        ),
                    },
                },
            },
            "caveats": ArcGISHubPlugin._CAVEATS_SCHEMA,
        },
    }
    FIND_PARCEL_OUTPUT_SCHEMA = {
        "type": "object",
        "required": ["query", "summary", "rows", "caveats"],
        "additionalProperties": False,
        "properties": {
            "query": {
                "type": "object",
                "properties": {
                    "item_id": {"type": "string"},
                    "parcel_field": {"type": "string"},
                    "parcel_id": {"type": "string"},
                    "variants": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Every format variant tried.",
                    },
                    "limit": {"type": "integer", "minimum": 0},
                },
            },
            "summary": {
                "type": "object",
                "required": ["returned", "matched", "canonical"],
                "properties": {
                    "returned": {"type": "integer", "minimum": 0},
                    "matched": {
                        "type": "boolean",
                        "description": (
                            "True when a variant matched exactly. When "
                            "false, see the parcel_not_found caveat's "
                            "`candidates` for near matches."
                        ),
                    },
                    "matched_values": {
                        "type": "array",
                        "items": {"type": ArcGISHubPlugin._SCALAR_TYPES},
                    },
                    "canonical": {
                        "type": ArcGISHubPlugin._SCALAR_TYPES,
                        "description": (
                            "The parcel id exactly as THIS layer stores "
                            "it -- use it verbatim in follow-up "
                            "queries. null when nothing matched."
                        ),
                    },
                },
            },
            "rows": {
                "type": "array",
                "description": (
                    "Raw attribute records in the layer's own types "
                    "(dates are epoch milliseconds)."
                ),
                "items": {"type": "object"},
            },
            "caveats": ArcGISHubPlugin._CAVEATS_SCHEMA,
        },
    }
    # Same schema as the base, with the hosted-layer wording MOA's tools
    # have always used.
    COVERAGE_OUTPUT_SCHEMA = _replace_text(
        ArcGISHubPlugin.COVERAGE_OUTPUT_SCHEMA,
        "Web Mercator on ArcGIS Online hosted layers, i.e.",
        "Web Mercator on MOA hosted layers, i.e.",
    )

    TOOL_TITLES = {
        **ArcGISHubPlugin.TOOL_TITLES,
        "find_parcel": "Find Parcel",
        "find_address": "Find Address",
        "find_intersection": "Find Intersection",
        "footprint_for_parcel": "Lot Coverage for Parcel",
    }

    TOOL_OUTPUT_SCHEMAS = {
        **ArcGISHubPlugin.TOOL_OUTPUT_SCHEMAS,
        "coverage_by_polygon": COVERAGE_OUTPUT_SCHEMA,
        "find_parcel": FIND_PARCEL_OUTPUT_SCHEMA,
        "find_address": FIND_ADDRESS_OUTPUT_SCHEMA,
        "find_intersection": FIND_INTERSECTION_OUTPUT_SCHEMA,
        "footprint_for_parcel": FOOTPRINT_OUTPUT_SCHEMA,
    }

    def _tool_definitions(self) -> List[ToolDefinition]:
        """The shared tools plus Anchorage's two parcel tools, in the
        order this server has always listed them."""
        city = (
            self.plugin_config.city_name if self.plugin_config else "Unknown"
        )
        find_parcel = ToolDefinition(
            name="find_parcel",
            description=(
                f"Look up a {city} parcel across the 4 MOA format "
                f"variants (`001-213-29`, `00121329`, "
                f"`00121329000`, `003-184-87-000`) in one query. "
                f"Pass any one form -- hyphens, leading zeros, "
                f"and 'Parcel ' prefixes are normalized. Falls "
                f"back to a LIKE search returning up to 5 "
                f"candidates on no exact match. Pre-flight "
                f"`get_layer_schema(item_id, keyword='parcel')` "
                f"to pick the right `parcel_field` -- usually "
                f"one of: Parcel_Num, Parcel_ID, GIS_ParcelNum8, "
                f"GIS_ParcelNum11."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "item_id": {
                        "type": "string",
                        "description": (
                            "ArcGIS item ID of a queryable "
                            "Feature/Map Service that has a "
                            "parcel-ID field."
                        ),
                    },
                    "parcel_field": {
                        "type": "string",
                        "description": (
                            "Name of the parcel-ID field on the "
                            "layer. CASE-SENSITIVE. Use "
                            "`get_layer_schema(item_id=<id>, "
                            "keyword='parcel')` to find it."
                        ),
                    },
                    "parcel_id": {
                        "type": "string",
                        "description": (
                            "The parcel ID in any common form: "
                            "'001-213-29', '00121329', "
                            "'00121329000', '003-184-87-000', "
                            "or even '1-213-29' (leading zeros "
                            "filled in). Hyphens and prefixes "
                            "are flexible."
                        ),
                    },
                    "out_fields": {
                        "type": "string",
                        "description": (
                            "Comma-separated field names to "
                            "return for matched records "
                            "(default '*')."
                        ),
                        "default": "*",
                    },
                    "limit": {
                        "type": "integer",
                        "description": (
                            "Max records to return (default 10, "
                            "max 100)."
                        ),
                        "default": 10,
                    },
                },
                "required": [
                    "item_id",
                    "parcel_field",
                    "parcel_id",
                ],
            },
        )
        footprint_for_parcel = ToolDefinition(
            name="footprint_for_parcel",
            description=(
                f"Real building-footprint lot coverage and ADU "
                f"headroom for ONE {city} parcel. Spatially joins "
                f"MOA building footprints to the parcel polygon, "
                f"CLIPS buildings shared across attached / "
                f"zero-lot-line rows to the lot line, computes "
                f"true ground area in an equal-area projection "
                f"(never the distorted Web-Mercator Shape__Area), "
                f"and compares against the zoning district's "
                f"max-lot-coverage cap (AMC Table 21.06-1). Use "
                f"for 'what % of this lot is built', 'can an ADU "
                f"fit', 'how much more footprint is allowed' "
                f"questions. Accepts any MOA parcel ID format. "
                f"For bulk screening across many parcels use "
                f"coverage_by_polygon instead (faster but "
                f"centroid-based, not clipped)."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "parcel_id": {
                        "type": "string",
                        "description": (
                            "MOA parcel number in any format: "
                            "'003-264-77', '00326477', "
                            "'00326477000', or "
                            "'003-264-77-000'."
                        ),
                    },
                },
                "required": ["parcel_id"],
            },
        )
        find_address = ToolDefinition(
            name="find_address",
            description=(
                f"START HERE when the question begins with a {city} "
                f"STREET ADDRESS. Give up to {self.ADDRESS_MAX} addresses "
                f"in one call; each comes back with its point (lon/lat), "
                f"community council, Assembly district, state house and "
                f"senate districts, ZIP and parcel number, read from "
                f"MOA's address points. Write addresses as people do "
                f"('632 West 6th Avenue, Suite 150, Anchorage AK 99501'): "
                f"direction, street type, unit, city and ZIP are handled, "
                f"and a miss returns near matches. Do not build WHERE "
                f"clauses on the address layer for this. For another "
                f"boundary (zoning, service area, school attendance "
                f"area) pass the returned lon/lat to spatial_query_point."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "addresses": {
                        "type": "array",
                        "items": {
                            "type": "string",
                            "maxLength": self.ENTRY_MAX_CHARS,
                        },
                        "minItems": 1,
                        "maxItems": self.ADDRESS_MAX,
                        "description": (
                            "Street addresses, one per entry: house "
                            "number and street, optionally unit, city, "
                            "ZIP. Not place names; for an intersection "
                            "use find_intersection."
                        ),
                    },
                    "cross_streets": {
                        "type": "boolean",
                        "default": False,
                        "description": (
                            "Also give each address's two nearest "
                            "street intersections (within "
                            f"{self.CROSS_STREETS_WITHIN_M:g} m) and "
                            "their distance."
                        ),
                    },
                },
                "required": ["addresses"],
            },
        )
        find_intersection = ToolDefinition(
            name="find_intersection",
            description=(
                f"Locate {city} street INTERSECTIONS: up to "
                f"{self.INTERSECTION_MAX} in one call, written as "
                f"people do ('Huffman Rd & Old Seward Hwy', 'DeBarr "
                f"and Muldoon', 'E 6th Ave / Gambell St'). Each comes "
                f"back with its point (lon/lat) and community council, "
                f"from MOA's street intersection points. Do not build "
                f"WHERE clauses on the intersection layer for this. "
                f"For the cross streets nearest an ADDRESS use "
                f"find_address with cross_streets=true."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "intersections": {
                        "type": "array",
                        "items": {
                            "type": "string",
                            "maxLength": self.ENTRY_MAX_CHARS,
                        },
                        "minItems": 1,
                        "maxItems": self.INTERSECTION_MAX,
                        "description": (
                            "Two street names per entry joined by &, "
                            "'and', / or @. Direction and street type "
                            "are optional."
                        ),
                    },
                },
                "required": ["intersections"],
            },
        )
        tools = super()._tool_definitions()
        names = [t.name for t in tools]
        tools.insert(names.index("get_distinct_values") + 1, find_parcel)
        tools.insert(names.index("get_distinct_values") + 2, find_address)
        tools.insert(
            names.index("get_distinct_values") + 3, find_intersection
        )
        tools.append(footprint_for_parcel)
        return tools

    async def _execute_extra_tool(
        self, tool_name: str, arguments: Dict[str, Any]
    ) -> Optional[Tuple[str, Dict[str, Any]]]:
        if tool_name == "find_parcel":
            return await self._find_parcel(arguments)
        if tool_name == "find_address":
            return await self._find_address(arguments)
        if tool_name == "find_intersection":
            return await self._find_intersection(arguments)
        if tool_name == "footprint_for_parcel":
            return await self._footprint_for_parcel(arguments)
        return None
