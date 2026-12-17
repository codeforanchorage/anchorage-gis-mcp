"""Anchorage-side findings from the 2026-12-14 review of a week of logs.

  * "10500 C Street" has no address point (the nearest on C St is
    11030), so find_address said not found and the session spent about
    ten more calls locating the block. The street layer's address
    ranges place the number on its block;
  * the assessor banner, ~1,900 characters about counting traps, led
    every one-parcel answer;
  * "right of way", "culvert", "plats" and "street centerlines" did
    not find the layers that hold them.
"""

from unittest.mock import AsyncMock

import pytest
from jsonschema import Draft202012Validator

from plugins.anchorage_gis.addresses import parse_address, point_on_range
from plugins.anchorage_gis.config_schema import AnchorageGISPluginConfig
from plugins.anchorage_gis.plugin import AnchorageGISPlugin

ADDRESSES = (
    "https://services2.arcgis.com/Ce3DhLRthdwbHlfF/arcgis/rest/services/"
    "Addresses_Hosted/FeatureServer/0"
)

# The two C St segments whose ranges hold 10500, as the layer has them.
C_ST_ODD = {
    "attributes": {
        "Street_Label": "C St",
        "STREET_NAME": "C",
        "Street_Prefix_Direction_Abbv": "",
        "Street_Suffix_Abbv": "St",
        "COMMUNITY": "Anchorage",
        "LEFT_ADDRESS_NUM_FROM": 10401,
        "LEFT_ADDRESS_NUM_TO": 10599,
        "RIGHT_ADDRESS_NUM_FROM": None,
        "RIGHT_ADDRESS_NUM_TO": None,
    },
    "geometry": {
        "paths": [[[-149.886139, 61.126683], [-149.88613, 61.124871]]]
    },
}
C_ST_EVEN = {
    "attributes": {
        "Street_Label": "C St",
        "STREET_NAME": "C",
        "Street_Prefix_Direction_Abbv": "",
        "Street_Suffix_Abbv": "St",
        "COMMUNITY": "Anchorage",
        "LEFT_ADDRESS_NUM_FROM": None,
        "LEFT_ADDRESS_NUM_TO": None,
        "RIGHT_ADDRESS_NUM_FROM": 10400,
        "RIGHT_ADDRESS_NUM_TO": 10598,
    },
    "geometry": {
        "paths": [
            [
                [-149.886477, 61.126681],
                [-149.886482, 61.125205],
                [-149.886366, 61.124696],
            ]
        ]
    },
}


@pytest.fixture
def plugin():
    config = {
        "portal_base_url": "https://muniorg.maps.arcgis.com/sharing/rest",
        "gallery_group_id": "c34ed10758ec4f4eb8aa6826ee5be3ff",
        "org_id": "Ce3DhLRthdwbHlfF",
        "city_name": "Municipality of Anchorage",
        "gallery_url": "https://example.org/gallery",
        "timeout": 30,
    }
    p = AnchorageGISPlugin(config)
    p.plugin_config = AnchorageGISPluginConfig(**config)
    p._resolve_layer_url = AsyncMock(return_value=ADDRESSES)
    p._reload_caveat = AsyncMock(return_value=None)
    return p


class TestPointOnRange:
    LINE = [[[-149.9, 61.10], [-149.9, 61.12]]]

    def test_share_of_the_way_along(self):
        lon, lat = point_on_range(self.LINE, 100, 200, 150)
        assert lon == pytest.approx(-149.9)
        assert lat == pytest.approx(61.11)
        assert point_on_range(self.LINE, 100, 200, 100) == (-149.9, 61.10)
        assert point_on_range(self.LINE, 100, 200, 200)[1] == pytest.approx(61.12)

    def test_a_range_that_runs_downwards(self):
        # 200 at the start of the line, 100 at its end.
        lat = point_on_range(self.LINE, 200, 100, 125)[1]
        assert lat == pytest.approx(61.115)

    def test_a_line_of_several_pieces(self):
        bent = [[[-149.9, 61.10], [-149.9, 61.11]], [[-149.9, 61.11], [-149.9, 61.14]]]
        assert point_on_range(bent, 0, 400, 300)[1] == pytest.approx(61.13)

    @pytest.mark.parametrize(
        "first,last,number",
        [(100, 200, 99), (100, 200, 201), (None, 200, 150), (100, None, 150),
         (True, 200, 150)],
    )
    def test_outside_or_unreadable_ranges(self, first, last, number):
        assert point_on_range(self.LINE, first, last, number) is None

    def test_unreadable_lines(self):
        assert point_on_range(None, 100, 200, 150) is None
        assert point_on_range([[["x", 1]]], 100, 200, 150) is None

    def test_a_single_number_range(self):
        assert point_on_range(self.LINE, 150, 150, 150) is not None


class TestStreetRangeFallback:
    def _serve(self, plugin, features):
        sent = []

        async def request(url, method="get", data=None, **kw):
            sent.append((url, data))
            return {"features": features}

        plugin._request_json_with_retry = AsyncMock(side_effect=request)

        async def no_address_points(layer_url, where):
            return {"rows": [], "cut": False}

        plugin._address_rows = no_address_points
        return sent

    @pytest.mark.asyncio
    async def test_a_number_with_no_address_point_is_placed_on_its_block(
        self, plugin
    ):
        sent = self._serve(plugin, [C_ST_ODD, C_ST_EVEN])
        result = await plugin.execute_tool(
            "find_address", {"addresses": ["10500 C Street, Anchorage AK"]}
        )
        assert result.success, result.error_message
        structured = result.structured_content
        errors = list(
            Draft202012Validator(
                AnchorageGISPlugin.FIND_ADDRESS_OUTPUT_SCHEMA
            ).iter_errors(structured)
        )
        assert not errors, [e.message for e in errors]
        (row,) = structured["rows"]
        assert row["status"] == "not_found"
        # 10500 is even, so the even side's range (10400-10598) is used.
        assert row["approximate"]["street"] == "C St"
        assert row["approximate"]["range"] == "10400-10598"
        assert row["approximate"]["lon"] == pytest.approx(-149.8865, abs=2e-4)
        assert 61.1247 < row["approximate"]["lat"] < 61.1267
        assert "lon" not in row and "parcel_id" not in row
        assert "not a property" in row["note"]
        text = result.content[0]["text"]
        assert "approximate point (lon, lat): -149.886" in text
        # One request to the street layer, on the name and the number.
        ((url, data),) = sent
        assert url.endswith("/query")
        assert "STREET_NAME IN ('C','C STREET')" in data["where"]
        assert "RIGHT_ADDRESS_NUM_FROM <= 10500" in data["where"]
        assert structured["summary"]["matched"] == 0

    @pytest.mark.asyncio
    async def test_no_range_holds_the_number(self, plugin):
        self._serve(plugin, [])
        result = await plugin.execute_tool(
            "find_address", {"addresses": ["99999 C Street"]}
        )
        (row,) = result.structured_content["rows"]
        assert "approximate" not in row
        assert "no street segment's address range holds it" in row["note"]

    @pytest.mark.asyncio
    async def test_the_other_direction_of_a_street_is_not_used(self, plugin):
        west = {
            "attributes": {
                **C_ST_EVEN["attributes"],
                "Street_Label": "W 6th Ave",
                "STREET_NAME": "6TH",
                "Street_Prefix_Direction_Abbv": "W",
                "Street_Suffix_Abbv": "Ave",
                "RIGHT_ADDRESS_NUM_FROM": 4000,
                "RIGHT_ADDRESS_NUM_TO": 4098,
            },
            "geometry": C_ST_EVEN["geometry"],
        }
        found = await self._points(plugin, [west], "4050 E 6th Ave")
        assert found == {}
        found = await self._points(plugin, [west], "4050 W 6th Ave")
        assert found[0]["street"] == "W 6th Ave"
        # No direction given: the segment is not ruled out.
        found = await self._points(plugin, [west], "4050 6th Ave")
        assert 0 in found

    async def _points(self, plugin, features, address):
        self._serve(plugin, features)
        return await plugin._street_range_points({0: parse_address(address)})

    @pytest.mark.asyncio
    async def test_a_failed_street_request_leaves_the_plain_answer(
        self, plugin
    ):
        self._serve(plugin, [])
        plugin._request_json_with_retry = AsyncMock(
            side_effect=RuntimeError("streets layer down")
        )
        result = await plugin.execute_tool(
            "find_address", {"addresses": ["10500 C Street"]}
        )
        assert result.success
        (row,) = result.structured_content["rows"]
        assert row["status"] == "not_found" and "approximate" not in row

    def test_the_request_size_is_find_addresss_own(self):
        assert AnchorageGISPlugin.ADDRESS_WHERE_MAX == 1900


class TestAssessorBanner:
    PROPERTY = AnchorageGISPlugin.PROPERTY_INFO_ITEM_ID

    def test_one_parcel_gets_the_short_note(self, plugin):
        structured = {
            "summary": {"returned": 1, "total_count": 1, "truncated": False},
            "caveats": [],
        }
        text = plugin._apply_result_banner(self.PROPERTY, "rows", structured)
        assert text.startswith("**Assessor data note")
        assert len(plugin.ASSESSOR_TRAP_BRIEF) < 500
        assert "ASSESSOR DATA TRAPS" not in text
        assert structured["caveats"][0]["code"] == "layer_notes"

    def test_a_count_gets_every_trap(self, plugin):
        structured = {
            "summary": {"returned": 1, "total_count": 98400, "truncated": True},
            "caveats": [],
        }
        text = plugin._apply_result_banner(self.PROPERTY, "rows", structured)
        assert text.startswith("**ASSESSOR DATA TRAPS")

    def test_other_layers_have_no_banner(self, plugin):
        assert plugin._apply_result_banner("a" * 32, "rows", {}) == "rows"


class TestAnchorageSynonyms:
    @pytest.mark.parametrize(
        "topic,expected",
        [
            ("right of way", ["easements"]),
            ("Right-of-Way", ["easements"]),
            ("culverts", ["storm drain"]),
            ("plats", ["subdivisions"]),
            ("street centerlines", ["streets"]),
            ("landmarks", ["historic"]),
            ("parks", []),
        ],
    )
    def test_alternatives(self, topic, expected):
        assert AnchorageGISPlugin._topic_alternatives(topic) == expected


# ── Found reviewing the above the same day ────────────────────────────


def _segment(label, name, suffix, direction="", lo=9911, hi=10021,
             community="Anchorage"):
    return {
        "attributes": {
            "Street_Label": label,
            "STREET_NAME": name,
            "Street_Prefix_Direction_Abbv": direction,
            "Street_Suffix_Abbv": suffix,
            "COMMUNITY": community,
            "LEFT_ADDRESS_NUM_FROM": lo,
            "LEFT_ADDRESS_NUM_TO": hi,
            "RIGHT_ADDRESS_NUM_FROM": None,
            "RIGHT_ADDRESS_NUM_TO": None,
        },
        "geometry": {"paths": [[[-149.7, 61.10], [-149.7, 61.11]]]},
    }


class TestStreetRangeNeverGuessesTheStreet:
    async def _points(self, plugin, features, address):
        plugin._request_json_with_retry = AsyncMock(
            return_value={"features": features}
        )
        return await plugin._street_range_points({0: parse_address(address)})

    @pytest.mark.asyncio
    async def test_a_different_street_type_is_a_different_street(self, plugin):
        road = _segment("Birch Rd", "BIRCH", "Rd")
        assert await self._points(plugin, [road], "10001 Birch Ln") == {}
        found = await self._points(plugin, [road], "10001 Birch Rd")
        assert found[0]["street"] == "Birch Rd"

    @pytest.mark.asyncio
    async def test_two_streets_that_fit_are_ambiguous(self, plugin):
        # The street layer stores the name in mixed case.
        east = _segment("E Harvard Ave", "Harvard", "Ave", "E", 200, 298)
        west = _segment("W Harvard Ave", "Harvard", "Ave", "W", 200, 298)
        for order in ([east, west], [west, east]):
            found = await self._points(plugin, order, "220 Harvard Ave")
            assert found == {
                0: {"ambiguous": ["220 E Harvard Ave (Anchorage)",
                                  "220 W Harvard Ave (Anchorage)"]}
            }
        found = await self._points(plugin, [east, west], "220 W Harvard Ave")
        assert found[0]["street"] == "W Harvard Ave"

    @pytest.mark.asyncio
    async def test_a_direction_given_must_be_the_segments(self, plugin):
        plain = _segment("Bliss St", "BLISS", "St", "", 400, 498)
        assert await self._points(plugin, [plain], "420 N Bliss St") == {}
        assert 0 in await self._points(plugin, [plain], "420 Bliss St")

    @pytest.mark.asyncio
    async def test_the_same_street_in_two_communities(self, plugin):
        here = _segment("Birch Rd", "BIRCH", "Rd")
        there = _segment("Birch Rd", "BIRCH", "Rd", community="Eagle River")
        found = await self._points(plugin, [here, there], "10001 Birch Rd")
        assert found[0]["ambiguous"] == [
            "10001 Birch Rd (Anchorage)", "10001 Birch Rd (Eagle River)",
        ]

    @pytest.mark.asyncio
    async def test_house_number_zero_is_not_placed(self, plugin):
        zero = _segment("C St", "C", "St", "", 0, 0)
        plugin._request_json_with_retry = AsyncMock(
            return_value={"features": [zero]}
        )
        assert await plugin._street_range_points(
            {0: parse_address("0 C St")}
        ) == {}
        plugin._request_json_with_retry.assert_not_awaited()

    def _no_address_points(self, plugin, by_number=()):
        async def rows(layer_url, where):
            if where.startswith("HOUSE_NUMBER = "):
                return {"rows": list(by_number), "cut": False}
            return {"rows": [], "cut": False}

        plugin._address_rows = rows

    @pytest.mark.asyncio
    async def test_similar_street_names_do_not_end_the_search(self, plugin):
        # 36TH is "similar" to 26TH and 136TH; that used to stop here.
        def row(name):
            return {
                "FULL_ADDRESS": f"1500 W {name} Ave", "HOUSE_NUMBER": 1500,
                "PREFIX_DIRECTIONAL": "W", "STREET_NAME": name,
                "STREET_TYPE": "AVE", "SUFFIX_DIRECTIONAL": "",
                "UNIT_TYPE": "", "UNIT_ID": "", "STATUS": "A",
            }

        self._no_address_points(plugin, [row("26TH"), row("136TH")])
        plugin._request_json_with_retry = AsyncMock(
            return_value={"features": [
                _segment("W 36th Ave", "36TH", "Ave", "W", 1500, 1598)
            ]}
        )
        result = await plugin.execute_tool(
            "find_address", {"addresses": ["1500 W 36th Ave"]}
        )
        (found,) = result.structured_content["rows"]
        assert found["approximate"]["street"] == "W 36th Ave"
        # 26TH and 136TH are other streets, not spellings of 36TH: they
        # are no longer offered (2026-12-16), and the note no longer
        # says that no street of that name has the number.
        assert "candidates" not in found
        assert "No address point on a street" not in found["note"]

    @pytest.mark.asyncio
    async def test_an_ambiguous_number_is_said_not_placed(self, plugin):
        self._no_address_points(plugin)
        plugin._request_json_with_retry = AsyncMock(
            return_value={"features": [
                _segment("E Harvard Ave", "HARVARD", "Ave", "E", 200, 298),
                _segment("W Harvard Ave", "HARVARD", "Ave", "W", 200, 298),
            ]}
        )
        result = await plugin.execute_tool(
            "find_address", {"addresses": ["220 Harvard Ave"]}
        )
        (found,) = result.structured_content["rows"]
        assert "approximate" not in found
        assert "more than one street (220 E Harvard Ave" in found["note"]

    @pytest.mark.asyncio
    async def test_a_time_out_in_the_street_look_keeps_the_finished_answer(
        self, plugin
    ):
        from arcgis_hub.plugin import UpstreamTimeoutError

        self._no_address_points(plugin)
        plugin._request_json_with_retry = AsyncMock(
            side_effect=UpstreamTimeoutError("slow")
        )
        result = await plugin.execute_tool(
            "find_address", {"addresses": ["10500 C Street"]}
        )
        assert result.success
        s = result.structured_content
        (found,) = s["rows"]
        # The ranges were never read, so the note must not say that no
        # range holds the number (it said so until 2026-12-16).
        assert "did not answer in time" in found["note"]
        assert "no street segment" not in found["note"]
        assert "search_incomplete" not in [c["code"] for c in s["caveats"]]


class TestPointOnRangeGaps:
    def test_no_point_lands_between_two_parts(self):
        parts = [[[0, 0], [0, 1]], [[5, 5], [5, 6]]]
        assert point_on_range(parts, 0, 100, 50) == (0.0, 1.0)
        lon, lat = point_on_range(parts, 0, 100, 75)
        assert (lon, lat) == (5.0, 5.5)


class TestFootprintIdWithLeadingZerosDropped:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("asked", ["0908111000", "908111000"])
    async def test_nine_and_ten_digits_name_one_record(self, plugin, asked):
        def feature(parcel_id, lot):
            return {
                "attributes": {
                    "Parcel_ID": parcel_id,
                    "GIS_ParcelNum11": "00908111000",
                    "Parcel_Address": "3600 DENALI ST",
                    "Land_Use": "Library",
                    "Lot_Size": lot,
                    "Zoning_District": "PLI",
                    "Total_Living_Units": 0,
                    "Condo_Unit_Number": None,
                },
                "geometry": {
                    "rings": [[[0, 0], [0, 20], [20, 20], [20, 0], [0, 0]]]
                },
            }

        plugin._request_json_with_retry = AsyncMock(
            return_value={
                "features": [
                    feature("00908111001", None),
                    feature("00908111000", 4306),
                ]
            }
        )
        plugin._paged_geojson_fetch = AsyncMock(return_value=[])
        text, structured = await plugin._footprint_for_parcel(
            {"parcel_id": asked}
        )
        assert "matched 2 parcel records" not in text
        assert structured["result"]["parcel_id"] == "00908111000"


class TestParcelFieldHint:
    def test_fields_named_like_a_parcel_number(self):
        f = AnchorageGISPlugin._parcel_fields_on_layer
        assert f(["Parcel_Account", "Parcel_ID_Count", "Name"]) == [
            "Parcel_Account"
        ]


class TestFootprintCoverageIsAPercentage:
    """coverage_pct was a percentage in coverage_by_polygon (42.0) and a
    ratio in footprint_for_parcel (0.42). Both are percentages now, and
    the district cap beside it is in the same unit."""

    def test_the_schema_names_percentages(self):
        from plugins.anchorage_gis.plugin import AnchorageGISPlugin

        schema = AnchorageGISPlugin.FOOTPRINT_OUTPUT_SCHEMA
        props = schema["properties"]["result"]["properties"]
        assert "PERCENTAGE" in props["coverage_pct"]["description"]
        assert "PERCENTAGE" in props["district_max_coverage_pct"]["description"]
        assert "district_max_coverage" not in props
