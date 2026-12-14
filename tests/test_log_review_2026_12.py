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
