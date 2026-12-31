"""Log review of 2026-12-29 (prod logs 12-22 to 12-30).

* find_intersection did not find a street written as one word that the
  layer stores as two ("DeArmoun Rd" / "De Armoun Rd", "McPhee" / "Mc
  Phee Ave", "Omalley" / "O'Malley Rd"), nor "New Seward Hwy", which
  the layer calls "Seward Hwy".
* Its not-found note was the same whether a name was unknown or both
  streets were on file and did not meet; one session made five more
  calls to tell the two apart.
* footprint_for_parcel described an outline with no assessment data
  (075-071-37-000, the parcel number on the address point of 147
  Hightower Rd) as a condominium unit.
* "building footprints" (asked three times) and "police beats" (asked
  again) had no synonym and no not-published note.
* find_address offered "1300 E ST" for "1300 E 15th Ave": the direction
  read as the street named E.
"""

import fnmatch
import re
from unittest.mock import AsyncMock

import pytest

from plugins.anchorage_gis.addresses import (
    close_streets,
    match_rows,
    parse_address,
)
from plugins.anchorage_gis.intersections import (
    close_labels,
    in_labels_clause,
    labels_for,
    loose_label_clause,
    street_readings,
    without_direction,
)
from tests.test_log_review_2026_12_16 import (  # noqa: F401  (fixture)
    _point,
    _valid,
    plugin,
)
from tests.test_find_address import row as _address_row
from tests.test_structured_output import FP_SCHEMA, _fp_parcel, _fp_run
from tests.test_structured_output import _validate as _validate_fp

POINTS = [
    _point(-149.8442, 61.0850, "De Armoun Rd", "Old Seward Hwy", oid=1),
    _point(-149.8065, 61.2240, "Mc Phee Ave", "N Flower St", oid=2),
    _point(-149.8341, 61.1230, "O'Malley Rd", "Lake Otis Pkwy", oid=3),
    _point(-149.8605, 61.1810, "E Tudor Rd", "Seward Hwy", oid=4),
    _point(-149.8635, 61.1808, "E Tudor Rd", "Old Seward Hwy", oid=5),
    _point(-149.7330, 61.2300, "Glenn Hwy", "Muldoon Rd", oid=6),
    _point(-149.9000, 61.1950, "W Benson Blvd", "Arctic Blvd", oid=7),
    _point(-149.7000, 61.2000, "Bentree Cir", "Muldoon Rd", oid=8),
]

_LIKE = re.compile(r"UPPER\((\w+)\) LIKE '([^']*)'")
_IN = re.compile(r"(\w+) IN \(((?:'(?:[^']|'')*',?)+)\)")


def _passes(clause, attributes):
    for field, pattern in _LIKE.findall(clause):
        value = str(attributes.get(field) or "").upper()
        if fnmatch.fnmatchcase(value, pattern.replace("%", "*")):
            return True
    for field, values in _IN.findall(clause):
        listed = [
            v.replace("''", "'")
            for v in re.findall(r"'((?:[^']|'')*)'", values)
        ]
        if attributes.get(field) in listed:
            return True
    return False


def serve_points(plugin, points=POINTS):  # noqa: F811
    """Answer intersection queries from ``points`` the way the layer
    would: each AND-ed group of LIKE / IN terms must hold."""
    wheres = []

    async def query(layer_url, extra):
        where = extra["where"]
        wheres.append(where)
        return [
            f
            for f in points
            if all(
                _passes(group, f["attributes"])
                for group in where.split(") AND (")
            )
        ]

    plugin._intersection_query = AsyncMock(side_effect=query)
    return wheres


async def _find(plugin, *texts):  # noqa: F811
    result = await plugin.execute_tool(
        "find_intersection", {"intersections": list(texts)}
    )
    assert result.success, result.error_message
    _valid(plugin, "find_intersection", result.structured_content)
    return result.structured_content["rows"]


class TestJoinedSpellings:
    def test_loose_clause_splits_a_long_word(self):
        clause = loose_label_clause("DEARMOUN")
        assert "LIKE '%DEARMOUN%'" in clause
        assert "LIKE '%DE%ARMOUN%'" in clause
        assert "LIKE '%D%EARMOUN%'" in clause
        # Letters and % only: safe inside the quoted literal.
        for pattern in re.findall(r"LIKE '([^']*)'", clause):
            assert re.fullmatch(r"[A-Z0-9%]+", pattern)

    def test_loose_clause_leaves_short_words_and_numbers(self):
        assert loose_label_clause("36TH") == (
            "(" + " OR ".join(
                f"UPPER(Street{i}) LIKE '%36TH%'" for i in range(1, 5)
            ) + ")"
        )
        assert "LIKE '%L%AKE" not in loose_label_clause("LAKE OTIS")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "text,streets",
        [
            ("DeArmoun Rd & Old Seward Hwy", "De Armoun Rd"),
            ("McPhee & Flower", "Mc Phee Ave"),
            ("Omalley & Lake Otis", "O'Malley Rd"),
            ("Omalley & LakeOtis", "Lake Otis Pkwy"),
        ],
    )
    async def test_a_name_written_as_one_word_is_found(
        self, plugin, text, streets  # noqa: F811
    ):
        serve_points(plugin)
        (row,) = await _find(plugin, text)
        assert row["status"] == "matched", row
        assert streets in row["places"][0]["streets"]

    @pytest.mark.asyncio
    async def test_a_pair_found_at_once_gets_no_second_look(
        self, plugin  # noqa: F811
    ):
        wheres = serve_points(plugin)
        (row,) = await _find(plugin, "De Armoun Rd & Old Seward Hwy")
        assert row["status"] == "matched"
        assert len(wheres) == 1


class TestNewSeward:
    def test_the_alias_is_one_of_the_readings(self):
        names = {r.name for r in street_readings("New Seward Hwy")}
        assert {"NEW SEWARD", "SEWARD"} <= names
        assert "SEWARD" not in {
            r.name for r in street_readings("Old Seward Hwy")
        }

    @pytest.mark.asyncio
    async def test_new_seward_is_seward_not_old_seward(
        self, plugin  # noqa: F811
    ):
        serve_points(plugin)
        (row,) = await _find(plugin, "Tudor & New Seward Hwy")
        assert row["status"] == "matched", row
        assert row["places"][0]["streets"] == ["E Tudor Rd", "Seward Hwy"]
        assert "note" not in row


class TestWhyNotFound:
    @pytest.mark.asyncio
    async def test_both_on_file_but_they_do_not_meet(
        self, plugin  # noqa: F811
    ):
        serve_points(plugin)
        (row,) = await _find(plugin, "Tudor & Glenn Hwy")
        assert row["status"] == "not_found"
        note = row["note"]
        assert "Both streets are on file" in note
        assert "E Tudor Rd" in note and "Glenn Hwy: Glenn Hwy" in note
        assert "do not meet" in note
        assert "spelled differently" not in note

    @pytest.mark.asyncio
    async def test_the_unknown_name_is_named_with_near_ones(
        self, plugin  # noqa: F811
    ):
        serve_points(plugin)
        (row,) = await _find(plugin, "Benson & Bentre")
        assert row["status"] == "not_found"
        note = row["note"]
        assert "No intersection point is on a street named Bentre" in note
        assert "names like it: Bentree Cir" in note
        assert "Benson is on file (W Benson Blvd)" in note
        assert "get_distinct_values" in note

    @pytest.mark.asyncio
    async def test_neither_name_on_file(self, plugin):  # noqa: F811
        serve_points(plugin)
        (row,) = await _find(plugin, "Zzyzx Rd & Qwerty Ave")
        note = row["note"]
        assert "street named Zzyzx Rd." in note
        assert "street named Qwerty Ave." in note
        assert "is on file" not in note

    @pytest.mark.asyncio
    async def test_a_failed_second_look_keeps_the_plain_note(
        self, plugin  # noqa: F811
    ):
        calls = []

        async def query(layer_url, extra):
            calls.append(extra)
            if len(calls) > 1:
                raise RuntimeError("Unable to perform query")
            return []

        plugin._intersection_query = AsyncMock(side_effect=query)
        (row,) = await _find(plugin, "Tudor & Glenn Hwy")
        assert row["status"] == "not_found"
        assert "No intersection point has both Tudor and Glenn Hwy" in (
            row["note"]
        )

    def test_helpers(self):
        asked = street_readings("Tudor")
        assert labels_for(asked, POINTS) == ["E Tudor Rd"]
        assert labels_for(street_readings("Zzyzx"), POINTS) == []
        assert in_labels_clause(["O'Malley Rd"]).startswith(
            "(Street1 IN ('O''Malley Rd') OR Street2 IN ("
        )
        assert close_labels("BENTRE", POINTS) == ["Bentree Cir"]
        assert close_labels("ZZYZX", POINTS) == []


class TestOutlineWithNoAssessment:
    @pytest.mark.asyncio
    async def test_an_outline_is_not_called_a_condo_unit(
        self, plugin  # noqa: F811
    ):
        outline = _fp_parcel(
            Parcel_ID="", Parcel_Address=None, Land_Use=None,
            Lot_Size=None,
        )
        text, structured = await _fp_run(plugin, [outline], [])
        _validate_fp(FP_SCHEMA, structured)
        assert structured["result"] is None
        (caveat,) = structured["caveats"]
        assert caveat["code"] == "no_assessment_record"
        assert "not a condominium unit" in caveat["message"]
        assert "no assessment record" in text
        assert "independent lot" not in text
        assert "spatial_query_point" in text

    @pytest.mark.asyncio
    async def test_a_condo_unit_keeps_its_message(
        self, plugin  # noqa: F811
    ):
        _, structured = await _fp_run(
            plugin, [_fp_parcel(Lot_Size=0.0, Condo_Unit_Number="4B")], []
        )
        assert structured["caveats"][0]["code"] == "no_independent_lot"


class TestTopics:
    @pytest.mark.parametrize(
        "topic", ["building footprints", "Building Footprint", "footprints"]
    )
    def test_footprints_are_buildings(self, plugin, topic):  # noqa: F811
        alternatives = [
            a.lower() for a in plugin._topic_alternatives(topic)
        ]
        assert "buildings" in alternatives

    @pytest.mark.parametrize(
        "topic", ["police beats", "beats", "APD beat map", "patrol areas"]
    )
    def test_police_beats_are_not_published(self, plugin, topic):  # noqa: F811
        caveat = plugin._not_published_caveat(topic)
        assert caveat and caveat["code"] == "not_published"
        assert "police beat" in caveat["message"]

    def test_other_police_topics_get_no_note(self, plugin):  # noqa: F811
        assert plugin._not_published_caveat("police stations") is None


# ── find_address: a direction is not a street name ────────────────────
# "1300 E 15th Ave" has no address point, and the look for similar
# street names offered "1300 E ST": the name less its last word was the
# direction, and E St is a street.


class TestDirectionIsNotAStreet:
    E_ST = [_address_row(1300, "E", "ST")]

    @pytest.mark.parametrize(
        "written",
        ["1300 E 15th Ave", "1300 E 15th", "1300 E Tudor", "1300 East 15th"],
    )
    def test_the_letter_street_is_not_offered(self, written):
        assert close_streets(parse_address(written), self.E_ST) == []

    @pytest.mark.parametrize("written", ["1300 E Stret", "1300 E Avnue"])
    def test_a_misspelt_type_after_the_letter_still_is(self, written):
        assert close_streets(parse_address(written), self.E_ST) == [
            "1300 E ST"
        ]

    def test_a_misspelt_type_after_a_name_still_is(self):
        rows = [_address_row(632, "6TH", "AVE", direction="W")]
        p = parse_address("632 W 6th Stret")
        assert close_streets(p, rows) == ["632 W 6TH AVE"]

    def test_the_letter_street_itself_still_matches(self):
        m = match_rows(parse_address("1300 E St"), self.E_ST)
        assert m.status == "matched"


# ── Log review of 2026-12-30 ──────────────────────────────────────────
# "W Dimond Blvd & Old Seward Hwy" was "both on file, do not meet": the
# street is E Dimond Blvd where it crosses Old Seward. "heritage land
# bank" found no layer: the layers are titled and tagged "HLB".

DIMOND = POINTS + [
    _point(-149.8640, 61.1447, "E Dimond Blvd", "Old Seward Hwy", oid=20),
    _point(-149.9100, 61.1400, "W Dimond Blvd", "Arctic Blvd", oid=21),
    _point(-149.8900, 61.2166, "W 6th Ave", "C St", oid=22),
    _point(-149.7600, 61.2166, "E 6th Ave", "Muldoon Rd", oid=23),
    _point(-149.7500, 61.2100, "Patterson St", "DeBarr Rd", oid=24),
]


class TestWrongDirection:
    @pytest.mark.asyncio
    async def test_the_other_direction_is_found_and_said(
        self, plugin  # noqa: F811
    ):
        serve_points(plugin, DIMOND)
        (row,) = await _find(plugin, "W Dimond Blvd & Old Seward Hwy")
        assert row["status"] == "matched", row
        assert row["places"][0]["streets"] == [
            "E Dimond Blvd", "Old Seward Hwy",
        ]
        assert "do not meet as written" in row["note"]
        assert "another direction" in row["note"]

    @pytest.mark.asyncio
    async def test_the_right_direction_gets_no_note(
        self, plugin  # noqa: F811
    ):
        wheres = serve_points(plugin, DIMOND)
        (row,) = await _find(plugin, "E Dimond Blvd & Old Seward Hwy")
        assert row["status"] == "matched"
        assert "note" not in row
        assert len(wheres) == 1

    @pytest.mark.asyncio
    async def test_streets_that_meet_under_no_direction_stay_not_found(
        self, plugin  # noqa: F811
    ):
        serve_points(plugin, DIMOND)
        (row,) = await _find(plugin, "E 6th Ave & Patterson St")
        assert row["status"] == "not_found"
        assert "Both streets are on file" in row["note"]

    @pytest.mark.asyncio
    async def test_no_direction_written_means_no_extra_query(
        self, plugin  # noqa: F811
    ):
        wheres = serve_points(plugin, DIMOND)
        (row,) = await _find(plugin, "Tudor & Glenn Hwy")
        assert row["status"] == "not_found"
        # the pair, the two names, the pair by stored labels
        assert len(wheres) == 4

    def test_without_direction(self):
        asked = street_readings("W Dimond Blvd")
        bare = without_direction(asked)
        assert all(not r.direction for r in bare)
        assert labels_for(bare, DIMOND) == [
            "E Dimond Blvd", "W Dimond Blvd",
        ]
        plain = street_readings("Glenn Hwy")
        assert without_direction(plain) == plain


class TestHeritageLandBank:
    @pytest.mark.parametrize(
        "topic",
        ["heritage land bank", "Heritage Land Bank", "land bank parcels"],
    )
    def test_the_land_bank_is_hlb(self, plugin, topic):  # noqa: F811
        assert "HLB" in plugin._topic_alternatives(topic)
