"""find_address: a street address as people write it -> MOA's address
point, with the districts and parcel number the point carries.

Built from two weeks of production use (reviewed 2026-12-07): about 100
addresses were resolved to community councils in one Claude.ai session
through hand-written WHERE clauses on Addresses_Hosted. The row shapes
below are the layer's own (checked live the same day).
"""

import re
from unittest.mock import AsyncMock

import pytest
from jsonschema import Draft202012Validator

from plugins.anchorage_gis.addresses import (
    close_streets,
    like_pattern,
    loose,
    match_rows,
    nearest_numbers,
    parse_address,
)
from plugins.anchorage_gis.config_schema import AnchorageGISPluginConfig
from plugins.anchorage_gis.plugin import AnchorageGISPlugin

LAYER = (
    "https://services2.arcgis.com/Ce3DhLRthdwbHlfF/arcgis/rest/services/"
    "Addresses_Hosted/FeatureServer/0"
)


def row(number, name, street_type="AVE", direction="", unit="", **extra):
    street = " ".join(
        p for p in (str(number), direction, name, street_type) if p
    )
    base = {
        "FULL_ADDRESS": f"{street.title()}{' Ste ' + unit if unit else ''}",
        "HOUSE_NUMBER": number,
        "PREFIX_DIRECTIONAL": direction,
        "STREET_NAME": name,
        "STREET_TYPE": street_type,
        "SUFFIX_DIRECTIONAL": "",
        "UNIT_TYPE": "STE" if unit else "",
        "UNIT_ID": unit,
        "ZIPCODE": 99501,
        "PARCEL_NUM_FORMATTED": "002-113-98-000",
        "STATUS": "A",
        "Council": "Downtown",
        "Assembly_Section": 1,
        "District": 17,
        "Senate": "I",
        "GRIDNUM": "SW1330",
        "GENERAL_AREA": "Anchorage",
        "__lon__": -149.895,
        "__lat__": 61.216,
    }
    base.update(extra)
    return base


def first(text):
    p = parse_address(text)
    r = p.readings[0]
    return p.house_number, r.direction, r.name, r.street_type, p.unit


# ── parsing ───────────────────────────────────────────────────────────


class TestParse:
    @pytest.mark.parametrize(
        "text,expected",
        [
            ("632 W 6th Ave", (632, "W", "6TH", "AVE", "")),
            (
                "632 West 6th Avenue, Suite 150, Anchorage, AK 99501",
                (632, "W", "6TH", "AVE", "150"),
            ),
            ("632 w. 6th ave ste 150", (632, "W", "6TH", "AVE", "150")),
            ("800 E Dimond Blvd #200", (800, "E", "DIMOND", "BLVD", "200")),
            (
                "5710 Lake Otis Pkwy Anchorage AK 99507",
                (5710, "", "LAKE OTIS", "PKWY", ""),
            ),
            (
                "12001 Old Glenn Hwy Eagle River",
                (12001, "", "OLD GLENN", "HWY", ""),
            ),
            # The city is also a street: it is not stripped here.
            ("17041 Eagle River Rd", (17041, "", "EAGLE RIVER", "RD", "")),
            ("1500 O'Malley Road", (1500, "", "O'MALLEY", "RD", "")),
            ("1281 E 19", (1281, "E", "19TH", "", "")),
            ("3330 C St", (3330, "", "C", "ST", "")),
            ("401 E 1 Ave", (401, "E", "1ST", "AVE", "")),
            ("812 W 112 Ave", (812, "W", "112TH", "AVE", "")),
            ("900 E 23rd Ave", (900, "E", "23RD", "AVE", "")),
        ],
    )
    def test_first_reading(self, text, expected):
        assert first(text) == expected

    def test_a_letter_street_named_like_a_direction_keeps_its_name(self):
        # "100 N St" is N Street, not a street with no name heading north.
        assert parse_address("100 N St").names == ["N", "ST", "N ST"]
        assert first("100 N St") == (100, "", "N", "ST", "")

    def test_every_plausible_name_is_kept(self):
        # BAXTER TERRACE is a street name; so the type may be the name.
        assert parse_address("2000 Baxter Terrace").names == [
            "BAXTER",
            "BAXTER TERRACE",
        ]
        assert parse_address("100 North Star St").names == [
            "STAR",
            "NORTH STAR",
            "STAR ST",
            "NORTH STAR ST",
        ]

    @pytest.mark.parametrize(
        "text,problem",
        [
            ("", "empty"),
            ("Dena'ina Center", "no_house_number"),
            ("5th and C", "no_house_number"),
            ("632", "no_street"),
        ],
    )
    def test_what_cannot_be_an_address_point(self, text, problem):
        assert parse_address(text).problem == problem

    def test_loose_spelling(self):
        assert loose("O'MALLEY") == loose("OMalley")
        assert loose("MT MC KINLEY") == loose("Mount McKinley")
        assert loose("ST JOHN'S") == loose("SAINT JOHNS")
        assert like_pattern("OMALLEY") == "O%M%A%L%L%E%Y"
        assert like_pattern("C") is None


# ── choosing the row ──────────────────────────────────────────────────


class TestMatch:
    def test_building_point_beats_its_suites(self):
        rows = [
            row(632, "6TH", direction="W", unit="150"),
            row(632, "6TH", direction="W"),
            row(632, "6TH", direction="W", unit="100"),
        ]
        m = match_rows(parse_address("632 W 6th Ave"), rows)
        assert m.status == "matched"
        assert m.row["UNIT_ID"] == ""
        assert m.unit_count == 2

    def test_a_named_unit_is_returned(self):
        rows = [
            row(632, "6TH", direction="W"),
            row(632, "6TH", direction="W", unit="150"),
        ]
        m = match_rows(parse_address("632 W 6th Ave Ste 150"), rows)
        assert m.row["UNIT_ID"] == "150"
        assert not m.notes

    def test_a_unit_that_is_not_there_says_so(self):
        rows = [row(632, "6TH", direction="W")]
        m = match_rows(parse_address("632 W 6th Ave #9"), rows)
        assert m.status == "matched"
        assert "Unit 9 is not an address point" in m.notes[0]
        assert "building's own point" in m.notes[0]

    def test_all_units_and_no_building_point(self):
        rows = [row(4608, "SPENARD", "RD", unit=str(i)) for i in (2, 1, 3)]
        m = match_rows(parse_address("4608 Spenard Rd"), rows)
        assert m.row["UNIT_ID"] == "1"
        assert "Every address point here is a unit (3)" in m.notes[0]

    def test_east_and_west_are_different_places(self):
        rows = [
            row(300, "5TH", direction="E", Council="Downtown"),
            row(300, "5TH", direction="W", Council="Downtown"),
        ]
        m = match_rows(parse_address("300 5th Ave"), rows)
        assert m.status == "ambiguous"
        assert m.candidates == ["300 E 5TH AVE", "300 W 5TH AVE"]
        assert m.row is None
        assert (
            match_rows(parse_address("300 W 5th Ave"), rows).row[
                "PREFIX_DIRECTIONAL"
            ]
            == "W"
        )

    def test_wrong_direction_is_not_matched(self):
        # 632 E 6th is not 632 W 6th; the caller said which.
        rows = [row(632, "6TH", direction="W")]
        assert match_rows(parse_address("632 E 6th Ave"), rows).status == (
            "not_found"
        )

    def test_a_missing_direction_is_supplied(self):
        rows = [row(300, "5TH", direction="E")]
        m = match_rows(parse_address("300 5th Ave"), rows)
        assert m.status == "matched"
        assert m.row["PREFIX_DIRECTIONAL"] == "E"

    def test_name_that_ends_in_a_street_type(self):
        rows = [row(2000, "BAXTER TERRACE", "CIR")]
        m = match_rows(parse_address("2000 Baxter Terrace"), rows)
        assert m.status == "matched"

    def test_rows_of_another_number_never_match(self):
        rows = [row(634, "6TH", direction="W")]
        assert (
            match_rows(parse_address("632 W 6th Ave"), rows).status
            == "not_found"
        )

    def test_spelling_match_is_labelled(self):
        rows = [row(1520, "O'MALLEY", "RD")]
        p = parse_address("1520 OMalley Rd")
        assert match_rows(p, rows).status == "not_found"
        m = match_rows(p, rows, is_loose=True)
        assert m.status == "matched"
        assert "stored as O'MALLEY" in m.notes[-1]

    def test_a_misspelt_type_is_offered_not_matched(self):
        rows = [row(632, "6TH", direction="W"), row(632, "EAGLE", "ST")]
        p = parse_address("632 W 6th Stret")
        assert match_rows(p, rows, is_loose=True).status == "not_found"
        assert close_streets(p, rows) == ["632 W 6TH AVE"]

    def test_nearest_numbers_on_the_street(self):
        rows = [
            row(n, "O'MALLEY", "RD") for n in (1260, 1520, 1590, 1750, 1900)
        ]
        assert nearest_numbers(parse_address("1500 OMalley Rd"), rows) == [
            "1520 O'MALLEY RD",
            "1590 O'MALLEY RD",
            "1260 O'MALLEY RD",
            "1750 O'MALLEY RD",
        ]

    def test_temporary_address_is_second_choice(self):
        rows = [
            row(10, "MAIN", "ST", STATUS="T", Council="Old"),
            row(10, "MAIN", "ST", STATUS="A", Council="New"),
        ]
        m = match_rows(parse_address("10 Main St"), rows)
        assert m.row["Council"] == "New"


# ── the tool ──────────────────────────────────────────────────────────


@pytest.fixture
def anchorage_config():
    return {
        "portal_base_url": "https://muniorg.maps.arcgis.com/sharing/rest",
        "gallery_group_id": "c34ed10758ec4f4eb8aa6826ee5be3ff",
        "org_id": "Ce3DhLRthdwbHlfF",
        "city_name": "Municipality of Anchorage",
        "gallery_url": "https://example.org/gallery",
        "timeout": 30,
    }


@pytest.fixture
def plugin(anchorage_config):
    p = AnchorageGISPlugin(anchorage_config)
    p.plugin_config = AnchorageGISPluginConfig(**anchorage_config)
    p._resolve_layer_url = AsyncMock(return_value=LAYER)
    p._reload_caveat = AsyncMock(return_value=None)
    return p


def serve(plugin, table):
    """Answer address queries from `table` the way the layer would,
    for the three WHERE shapes the tool sends."""
    wheres = []

    async def fake(layer_url, where):
        wheres.append(where)
        if re.fullmatch(r"HOUSE_NUMBER = \d+( OR HOUSE_NUMBER = \d+)*", where):
            numbers = {int(n) for n in re.findall(r"\d+", where)}
            rows = [r for r in table if r["HOUSE_NUMBER"] in numbers]
        elif "BETWEEN" in where:
            rows = [r for r in table if not r["UNIT_ID"]]
        else:
            rows = [
                r
                for r in table
                if f"HOUSE_NUMBER = {r['HOUSE_NUMBER']} " in where
                and "'" + r["STREET_NAME"].replace("'", "''") + "'" in where
            ]
        return {"rows": [dict(r) for r in rows], "cut": False}

    plugin._address_rows = fake
    return wheres


def schema(plugin):
    return {t.name: t for t in plugin.get_tools()}["find_address"]


class TestTool:
    def test_it_is_listed_with_a_schema(self, plugin):
        tool = schema(plugin)
        assert tool.title == "Find Address"
        assert tool.input_schema["properties"]["addresses"]["type"] == "array"
        Draft202012Validator.check_schema(tool.output_schema)

    @pytest.mark.asyncio
    async def test_batch_in_one_request_in_input_order(self, plugin):
        wheres = serve(
            plugin,
            [
                row(632, "6TH", direction="W"),
                row(1340, "GAMBELL", "ST", Council="Fairview"),
            ],
        )
        result = await plugin.execute_tool(
            "find_address",
            {"addresses": ["1340 Gambell St", "632 West 6th Avenue"]},
        )
        assert result.success, result.error_message
        s = result.structured_content
        Draft202012Validator(schema(plugin).output_schema).validate(s)
        assert len(wheres) == 1
        assert [r["community_council"] for r in s["rows"]] == [
            "Fairview",
            "Downtown",
        ]
        assert s["summary"] == {
            "requested": 2,
            "matched": 2,
            "ambiguous": 0,
            "not_found": 0,
            "unreadable": 0,
        }
        assert s["caveats"] == []
        top = s["rows"][1]
        assert (top["lon"], top["lat"]) == (-149.895, 61.216)
        assert top["parcel_id"] == "002-113-98-000"
        assert top["assembly_district"] == 1
        assert "community council: Fairview" in result.content[0]["text"]

    @pytest.mark.asyncio
    async def test_misses_get_candidates_and_a_caveat(self, plugin):
        serve(
            plugin,
            [
                row(1520, "O'MALLEY", "RD"),
                row(632, "6TH", direction="W"),
            ],
        )
        result = await plugin.execute_tool(
            "find_address",
            {
                "addresses": [
                    "1500 OMalley Rd",
                    "632 W 6th Stret",
                    "Dena'ina Center",
                    "1520 OMALLEY RD",
                ]
            },
        )
        assert result.success, result.error_message
        s = result.structured_content
        Draft202012Validator(schema(plugin).output_schema).validate(s)
        near, typo, place, spelt = s["rows"]
        assert near["status"] == "not_found"
        assert near["candidates"] == ["1520 O'MALLEY RD"]
        assert "community_council" not in near
        assert typo["candidates"] == ["632 W 6TH AVE"]
        assert place["status"] == "unreadable"
        assert spelt["status"] == "matched"
        assert "stored as O'MALLEY" in spelt["note"]
        (caveat,) = s["caveats"]
        assert caveat["code"] == "addresses_unresolved"
        assert caveat["count"] == 3

    @pytest.mark.asyncio
    async def test_a_reloading_layer_is_flagged(self, plugin):
        serve(plugin, [])
        plugin._reload_caveat = AsyncMock(
            return_value={"code": "layer_reloading", "message": "reloading"}
        )
        result = await plugin.execute_tool(
            "find_address", {"addresses": ["5710 Lake Otis Pkwy"]}
        )
        codes = [c["code"] for c in result.structured_content["caveats"]]
        assert codes[0] == "layer_reloading"
        plugin._reload_caveat.assert_awaited_once_with(LAYER, empty=True)

    @pytest.mark.asyncio
    async def test_apostrophes_are_escaped(self, plugin):
        wheres = serve(plugin, [])
        await plugin.execute_tool(
            "find_address", {"addresses": ["1500 O'Malley Rd"]}
        )
        assert "'O''MALLEY'" in wheres[0]

    @pytest.mark.asyncio
    async def test_a_cut_chunk_is_split_and_asked_again(self, plugin):
        asked = []

        async def fake(layer_url, where):
            asked.append(where)
            return {"rows": [], "cut": " OR " in where}

        plugin._address_rows = fake
        await plugin._address_fetch(LAYER, ["a", "b", "c"])
        assert asked == ["a OR b OR c", "a", "b OR c", "b", "c"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "args",
        [{}, {"addresses": []}, {"addresses": ["  "]}],
    )
    async def test_nothing_to_look_up(self, plugin, args):
        result = await plugin.execute_tool("find_address", args)
        assert not result.success
        assert "addresses is required" in result.error_message

    @pytest.mark.asyncio
    async def test_too_many(self, plugin):
        result = await plugin.execute_tool(
            "find_address",
            {"addresses": [f"{n} Main St" for n in range(1, 60)]},
        )
        assert not result.success
        assert "At most 50" in result.error_message

    @pytest.mark.asyncio
    async def test_a_string_of_lines_is_accepted(self, plugin):
        serve(plugin, [row(632, "6TH", direction="W")])
        result = await plugin.execute_tool(
            "find_address", {"addresses": "632 W 6th Ave\n632 W 6TH AVE"}
        )
        assert result.success, result.error_message
        assert result.structured_content["summary"]["matched"] == 2


# ── review of 2026-12-07: wrong street, dropped unit, over-long WHERE ──


class TestSpellingMatchKeepsDirectionAndType:
    """The second, spelling-tolerant pass matched on the street name
    alone: 632 E 6th Ave came back as 632 W 6TH AVE, 'matched', with
    the Downtown council (E 6th is Fairview)."""

    def test_a_contradicted_direction_is_offered_not_matched(self):
        m = match_rows(
            parse_address("632 E 6th Ave"),
            [row(632, "6TH", direction="W")],
            is_loose=True,
        )
        assert m.status == "not_found"
        assert m.row is None
        assert m.candidates == ["632 W 6TH AVE"]
        assert "direction" in m.notes[0]

    def test_a_contradicted_street_type_is_offered_not_matched(self):
        m = match_rows(
            parse_address("100 Birch St"),
            [row(100, "BIRCH", "RD")],
            is_loose=True,
        )
        assert m.status == "not_found"
        assert m.candidates == ["100 BIRCH RD"]

    def test_the_street_that_agrees_wins_over_the_one_that_does_not(self):
        m = match_rows(
            parse_address("632 E 6th Ave"),
            [row(632, "6TH", direction="W"), row(632, "6TH", direction="E")],
            is_loose=True,
        )
        assert m.status == "matched"
        assert m.row["PREFIX_DIRECTIONAL"] == "E"

    def test_spelling_alone_still_matches(self):
        m = match_rows(
            parse_address("1500 OMalley Rd"),
            [row(1500, "O'MALLEY", "RD", "E")],
            is_loose=True,
        )
        assert m.status == "matched"

    def test_a_direction_the_layer_does_not_store_contradicts_nothing(self):
        m = match_rows(
            parse_address("1500 W OMalley Rd"),
            [row(1500, "O'MALLEY", "RD")],
            is_loose=True,
        )
        assert m.status == "matched"

    @pytest.mark.asyncio
    async def test_the_tool_reports_it_as_not_found(self, plugin):
        serve(plugin, [row(632, "6TH", direction="W")])
        result = await plugin.execute_tool(
            "find_address", {"addresses": ["632 E 6th Ave"]}
        )
        s = result.structured_content
        rec = s["rows"][0]
        assert rec["status"] == "not_found"
        assert "community_council" not in rec
        assert rec["candidates"] == ["632 W 6TH AVE"]
        assert s["summary"]["matched"] == 0


class TestUnitAfterAComma:
    @pytest.mark.parametrize(
        "text,unit",
        [
            ("632 W 6th Ave, Apt #5, Anchorage", "5"),
            ("632 W 6th Ave, Ste. 150", "150"),
            ("632 W 6th Ave, # 12", "12"),
            ("632 W 6th Ave, #12", "12"),
            ("632 W 6th Ave, Suite 150, Anchorage, AK 99501", "150"),
            ("632 W 6th Ave, Apt", ""),
        ],
    )
    def test_unit_is_read(self, text, unit):
        p = parse_address(text)
        assert p.unit == unit
        assert p.readings[0].name == "6TH"


class TestWhereLength:
    """Ten nearest-number clauses in one request ran to ~2,500
    characters and WhereValidator failed the whole call."""

    @pytest.mark.asyncio
    async def test_a_batch_of_misses_answers_every_address(self, plugin):
        from arcgis_hub.where_validator import WhereValidator

        wheres = []

        async def fake(layer_url, where):
            wheres.append(WhereValidator.validate(where))
            return {"rows": [], "cut": False}

        plugin._address_rows = fake
        streets = [
            "W Northern Lights Blvd", "Old Seward Hwy", "E Tudor Rd",
            "Lake Otis Pkwy", "Abbott Rd", "Minnesota Dr", "Jewel Lake Rd",
            "E Dimond Blvd", "W Benson Blvd", "Spenard Rd", "Muldoon Rd",
            "DeBarr Rd",
        ]
        addresses = [f"{9000 + i} {s}" for i, s in enumerate(streets)]
        result = await plugin.execute_tool(
            "find_address", {"addresses": addresses}
        )
        assert result.success, result.error_message
        rows = result.structured_content["rows"]
        assert [r["status"] for r in rows] == ["not_found"] * len(streets)
        assert sum("BETWEEN" in w for w in wheres) > 1

    @pytest.mark.asyncio
    async def test_chunks_are_packed_by_length(self, plugin):
        asked = []

        async def fake(layer_url, where):
            asked.append(where)
            return {"rows": [], "cut": False}

        plugin._address_rows = fake
        clause = "x" * 600
        await plugin._address_fetch(LAYER, [clause] * 7)
        assert [w.count(" OR ") + 1 for w in asked] == [3, 3, 1]
        assert all(len(w) <= 2000 for w in asked)

    @pytest.mark.asyncio
    async def test_one_absurd_address_does_not_fail_the_others(self, plugin):
        from arcgis_hub.where_validator import WhereValidator

        table = [row(632, "6TH", direction="W")]
        answer = serve(plugin, table)
        inner = plugin._address_rows

        async def checked(layer_url, where):
            return await inner(layer_url, WhereValidator.validate(where))

        plugin._address_rows = checked
        long_one = "700 " + " ".join(["Verylongstreetname"] * 60) + " Ave"
        result = await plugin.execute_tool(
            "find_address", {"addresses": ["632 W 6th Ave", long_one]}
        )
        assert result.success, result.error_message
        statuses = [r["status"] for r in result.structured_content["rows"]]
        assert statuses == ["matched", "not_found"]
        assert answer


class TestManyMisses:
    """The second pass asked for every address point with any of 50
    house numbers in one request (~12,000 rows against a 2,000 limit),
    re-asked it in halves one after another, and a call that ran out of
    time lost the addresses it had already matched."""

    @pytest.mark.asyncio
    async def test_by_number_requests_stay_small(self, plugin):
        wheres = serve(plugin, [])
        addresses = [f"{1000 + 2 * i} Nowhere St" for i in range(50)]
        result = await plugin.execute_tool(
            "find_address", {"addresses": addresses}
        )
        assert result.success, result.error_message
        by_number = [w for w in wheres if w.startswith("HOUSE_NUMBER = ")
                     and "STREET_NAME" not in w]
        assert len(by_number) == 13
        assert max(w.count("HOUSE_NUMBER") for w in by_number) == 4

    @pytest.mark.asyncio
    async def test_a_number_cut_at_the_row_limit_says_so(self, plugin):
        async def fake(layer_url, where):
            return {
                "rows": [],
                "cut": "STREET_NAME" not in where
                and "HOUSE_NUMBER = 100" in where,
            }

        plugin._address_rows = fake
        result = await plugin.execute_tool(
            "find_address", {"addresses": ["100 Nowhere St", "102 Nowhere St"]}
        )
        first, second = result.structured_content["rows"]
        assert "not all were read" in first["note"]
        assert "not all were read" not in second["note"]

    @pytest.mark.asyncio
    async def test_running_out_of_time_keeps_what_matched(self, plugin):
        from arcgis_hub.plugin import UpstreamTimeoutError

        inner = serve(plugin, [row(632, "6TH", direction="W")])
        answer = plugin._address_rows

        async def slow(layer_url, where):
            if "STREET_NAME" not in where:
                raise UpstreamTimeoutError("budget spent")
            return await answer(layer_url, where)

        plugin._address_rows = slow
        result = await plugin.execute_tool(
            "find_address",
            {"addresses": ["632 W 6th Ave", "700 Nowhere St"]},
        )
        assert result.success, result.error_message
        s = result.structured_content
        Draft202012Validator(schema(plugin).output_schema).validate(s)
        assert [r["status"] for r in s["rows"]] == ["matched", "not_found"]
        assert s["rows"][0]["community_council"] == "Downtown"
        assert "ran out of time" in s["rows"][1]["note"]
        assert "search_incomplete" in [c["code"] for c in s["caveats"]]
        assert inner
