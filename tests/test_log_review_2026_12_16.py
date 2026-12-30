"""Findings from the 2026-12-16 review of two days of Anchorage GIS logs.

* find_address: "216 Bunn St" came back ambiguous although that exact
  address exists (216 N Bunn St is another parcel), and "312 N Lane St"
  matched 312 LANE ST with only "Matched on spelling" -- the N dropped
  without a word.
* find_address: 900 E 36th Ave said "No street of that name has this
  number" beside an approximate point on E 36th Ave, and offered 900 E
  6TH and 900 W 86TH as near matches.
* find_address: one slow answer from the street layer (13.6 s) held a
  two-address call for 14 s; the street-range batches ran one by one.
* find_intersection (new): sessions located intersections with
  hand-written LIKE clauses on Streets_Intersections_Hosted and found
  the cross streets of ~30 addresses with one spatial_query_point each.
"""

import asyncio
from unittest.mock import AsyncMock

import pytest
from jsonschema import Draft202012Validator

from plugins.anchorage_gis.addresses import (
    close_streets,
    match_rows,
    parse_address,
)
from plugins.anchorage_gis.config_schema import AnchorageGISPluginConfig
from plugins.anchorage_gis.intersections import (
    label_clause,
    label_match,
    match_intersections,
    nearest_intersections,
    split_intersection,
    street_readings,
)
from plugins.anchorage_gis.plugin import AnchorageGISPlugin
from tests.test_find_address import row, serve

LAYER = (
    "https://services2.arcgis.com/Ce3DhLRthdwbHlfF/arcgis/rest/services/"
    "Addresses_Hosted/FeatureServer/0"
)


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
    p._resolve_layer_url = AsyncMock(return_value=LAYER)
    p._reload_caveat = AsyncMock(return_value=None)
    return p


def _valid(plugin, tool, structured):
    schema = plugin.TOOL_OUTPUT_SCHEMAS[tool]
    errors = list(Draft202012Validator(schema).iter_errors(structured))
    assert not errors, [e.message for e in errors]


# ── directions ────────────────────────────────────────────────────────


class TestDirections:
    BUNN = [
        row(216, "BUNN", "ST", direction="N", Council="Mountain View"),
        row(216, "BUNN", "ST", Council="Russian Jack Park"),
    ]

    def test_the_address_as_written_wins_over_ambiguous(self):
        m = match_rows(parse_address("216 Bunn St"), self.BUNN)
        assert m.status == "matched"
        assert m.row["PREFIX_DIRECTIONAL"] == ""
        assert m.row["Council"] == "Russian Jack Park"
        assert "216 N BUNN ST" in m.notes[0]

    def test_the_direction_given_still_picks_its_street(self):
        m = match_rows(parse_address("216 N Bunn St"), self.BUNN)
        assert m.status == "matched"
        assert m.row["PREFIX_DIRECTIONAL"] == "N"
        assert not m.notes

    def test_east_and_west_with_no_blank_stay_ambiguous(self):
        rows = [
            row(300, "5TH", direction="E"),
            row(300, "5TH", direction="W"),
        ]
        assert match_rows(parse_address("300 5th Ave"), rows).status == (
            "ambiguous"
        )

    def test_a_dropped_direction_is_said(self):
        rows = [row(312, "LANE", "ST")]
        p = parse_address("312 N Lane St")
        assert match_rows(p, rows).status == "not_found"
        m = match_rows(p, rows, is_loose=True)
        assert m.status == "matched"
        assert any("the N written is not part of it" in n for n in m.notes)
        # Nothing was spelt differently.
        assert not any("spelling" in n for n in m.notes)

    def test_a_name_that_begins_with_a_direction_is_not_a_direction(self):
        m = match_rows(
            parse_address("300 North Star St"),
            [row(300, "NORTH STAR", "ST")],
        )
        assert m.status == "matched"
        assert not m.notes

    def test_a_spelling_match_still_says_so(self):
        m = match_rows(
            parse_address("1520 OMalley Rd"),
            [row(1520, "O'MALLEY", "RD")],
            is_loose=True,
        )
        assert m.notes == ["Matched on spelling: stored as O'MALLEY."]

    @pytest.mark.asyncio
    async def test_the_tool(self, plugin):
        serve(plugin, self.BUNN)
        plugin._street_range_points = AsyncMock(return_value={})
        result = await plugin.execute_tool(
            "find_address", {"addresses": ["216 Bunn St"]}
        )
        s = result.structured_content
        _valid(plugin, "find_address", s)
        assert s["summary"]["matched"] == 1
        assert s["rows"][0]["community_council"] == "Russian Jack Park"


# ── numbered streets are not near spellings ───────────────────────────


class TestNumberedStreets:
    def _rows(self, *names):
        return [row(900, n, direction="E") for n in names]

    def test_another_numbered_street_is_not_offered(self):
        p = parse_address("900 E 36th Ave")
        assert close_streets(p, self._rows("6TH", "86TH", "136TH")) == []

    def test_a_misspelt_name_still_is(self):
        p = parse_address("900 E Tudr Rd")
        rows = [row(900, "TUDOR", "RD", direction="E")]
        assert close_streets(p, rows) == ["900 E TUDOR RD"]


# ── the street-range look is capped and parallel ──────────────────────


class TestStreetRangeCap:
    @pytest.mark.asyncio
    async def test_a_slow_street_layer_is_cut_off(self, plugin):
        plugin.STREET_RANGE_TIMEOUT_S = 0.05

        async def slow(*args, **kwargs):
            await asyncio.sleep(5)
            return {"features": []}

        plugin._request_json_with_retry = AsyncMock(side_effect=slow)
        loop = asyncio.get_running_loop()
        start = loop.time()
        found = await plugin._street_range_points(
            {0: parse_address("10500 C St")}
        )
        assert found is None
        assert loop.time() - start < 1

    @pytest.mark.asyncio
    async def test_batches_run_together(self, plugin):
        running = []
        peak = []

        async def ask(*args, **kwargs):
            running.append(1)
            peak.append(len(running))
            await asyncio.sleep(0.01)
            running.pop()
            return {"features": []}

        plugin._request_json_with_retry = AsyncMock(side_effect=ask)
        wanted = {
            i: parse_address(f"{1000 + i} Street{i} Rd") for i in range(24)
        }
        await plugin._street_range_points(wanted)
        assert plugin._request_json_with_retry.await_count == 4
        assert max(peak) > 1

    @pytest.mark.asyncio
    async def test_the_tool_says_the_ranges_were_not_read(self, plugin):
        serve(plugin, [])
        plugin._street_range_points = AsyncMock(return_value=None)
        result = await plugin.execute_tool(
            "find_address", {"addresses": ["10500 C St"]}
        )
        (found,) = result.structured_content["rows"]
        assert found["status"] == "not_found"
        assert "did not answer in time" in found["note"]
        assert "no street segment" not in found["note"]


# ── intersections: reading the names ──────────────────────────────────


class TestIntersectionText:
    @pytest.mark.parametrize(
        "text,expected",
        [
            ("Huffman Rd & Old Seward Hwy", ("Huffman Rd", "Old Seward Hwy")),
            ("DeBarr and Muldoon", ("DeBarr", "Muldoon")),
            ("E 6th Ave / Gambell St", ("E 6th Ave", "Gambell St")),
            ("Tudor @ Lake Otis, Anchorage AK", ("Tudor", "Lake Otis")),
            ("Tudor at Lake Otis", ("Tudor", "Lake Otis")),
            ("Tudor", None),
            ("A & B & C", None),
            ("", None),
        ],
    )
    def test_split(self, text, expected):
        assert split_intersection(text) == expected

    def test_a_name_that_holds_a_separator_word_is_kept(self):
        # "Atkinson" and "Sandlewood" hold "at" and "and" inside words.
        assert split_intersection("Atkinson Dr & Sandlewood Pl") == (
            "Atkinson Dr",
            "Sandlewood Pl",
        )

    @pytest.mark.parametrize(
        "asked,label,score",
        [
            ("6th", "E 6th Ave", 2),
            ("E 6th Ave", "E 6th Ave", 2),
            ("E 6th Ave", "W 6th Ave", 0),
            ("6th Ave", "16th Ave", 0),
            ("Seward Hwy", "Seward Hwy", 2),
            ("Seward Hwy", "Old Seward Hwy", 1),
            ("Bragaw", "N Bragaw St", 2),
            ("Bragaw St", "Glenn SB on Bragaw", 1),
            ("O Malley", "O'Malley Rd", 2),
            ("Mc Phee", "Mc Phee Ave", 2),
            ("Tudor Rd", "Tudor Ct", 0),
            ("C St", "C St", 2),
        ],
    )
    def test_label_match(self, asked, label, score):
        assert label_match(street_readings(asked), label) == score

    def test_clause_is_words_in_order(self):
        clause = label_clause("O'MALLEY")
        assert "LIKE '%O%MALLEY%'" in clause
        assert clause.count("UPPER(") == 4
        assert "'" not in clause.replace("'%O%MALLEY%'", "")


def _point(lon, lat, *labels, council="Downtown", oid=1):
    attributes = {
        f"Street{i + 1}": lab for i, lab in enumerate(labels)
    }
    attributes.update(
        {"Community_Council": council, "IntersectionID": oid}
    )
    return {"attributes": attributes, "geometry": {"x": lon, "y": lat}}


class TestMatchIntersections:
    def _match(self, a, b, features):
        return match_intersections(
            street_readings(a), street_readings(b), features
        )

    def test_ramp_points_are_one_place(self):
        places, partial = self._match(
            "Bragaw",
            "Glenn Hwy",
            [
                _point(-149.8084, 61.2211, "Glenn Hwy", "Bragaw St", oid=1),
                _point(-149.8085, 61.2213, "Bragaw St", "Glenn Hwy", oid=2),
                _point(-149.80, 61.20, "Bragaw St", "E 20th Ave", oid=3),
            ],
        )
        assert len(places) == 1
        assert places[0]["intersection_ids"] == [1, 2]
        assert not partial

    def test_two_crossings_are_two_places(self):
        places, _ = self._match(
            "Lake Otis",
            "Abbott Rd",
            [
                _point(-149.83, 61.14, "Lake Otis Pkwy", "Abbott Rd"),
                _point(-149.80, 61.14, "Abbott Rd", "Lake Otis Pkwy"),
            ],
        )
        assert len(places) == 2

    def test_the_exact_street_beats_one_that_holds_the_name(self):
        places, partial = self._match(
            "Seward Hwy",
            "Tudor",
            [
                _point(-149.86, 61.18, "E Tudor Rd", "Seward Hwy"),
                _point(-149.87, 61.10, "Old Seward Hwy", "Tudor Rd"),
            ],
        )
        assert [p["streets"] for p in places] == [
            ["E Tudor Rd", "Seward Hwy"]
        ]
        assert not partial

    def test_only_a_name_that_holds_it_is_flagged(self):
        places, partial = self._match(
            "Seward Hwy",
            "Huffman",
            [_point(-149.86, 61.10, "Huffman Rd", "Old Seward Hwy")],
        )
        assert len(places) == 1 and partial

    def test_one_street_on_both_labels_is_not_a_crossing(self):
        places, _ = self._match(
            "Bragaw",
            "Bragaw",
            [_point(-149.8, 61.2, "Bragaw St", "Unnamed Rd")],
        )
        assert places == []


class TestNearestIntersections:
    def test_nearest_named_first(self):
        found = nearest_intersections(
            (-149.8992, 61.2040),
            [
                _point(-149.8992, 61.2042, "Bunker St", "Unnamed Rd"),
                _point(-149.8992, 61.2050, "Bunker St", "W 18th Ave"),
                _point(-149.8992, 61.2045, "Bunker St", "W 17th Ave"),
                _point(-149.8992, 61.2100, "Bunker St", "W 13th Ave"),
            ],
            within_m=250,
        )
        assert [f["streets"] for f in found] == [
            ["Bunker St", "W 17th Ave"],
            ["Bunker St", "W 18th Ave"],
        ]
        assert 50 <= found[0]["distance_m"] <= 60


# ── the tools ─────────────────────────────────────────────────────────


class TestFindIntersectionTool:
    def test_listed_with_schemas(self, plugin):
        tools = {t.name: t for t in plugin.get_tools()}
        tool = tools["find_intersection"]
        assert tool.title == "Find Intersection"
        Draft202012Validator.check_schema(tool.output_schema)
        assert "cross_streets" in (
            tools["find_address"].input_schema["properties"]
        )
        names = list(tools)
        assert names.index("find_intersection") == (
            names.index("find_address") + 1
        )

    @pytest.mark.asyncio
    async def test_matched_multiple_not_found_unreadable(self, plugin):
        def answer(url, method=None, data=None, params=None):
            where = (data or {}).get("where", "")
            if "HUFFMAN" in where:
                return {
                    "features": [
                        _point(-149.8633, 61.1086, "Huffman Rd",
                               "Old Seward Hwy", council="Old Seward")
                    ]
                }
            if "ABBOTT" in where:
                return {
                    "features": [
                        _point(-149.83, 61.14, "Lake Otis Pkwy", "Abbott Rd"),
                        _point(-149.80, 61.14, "Abbott Rd", "Lake Otis Pkwy"),
                    ]
                }
            return {"features": []}

        plugin._request_json_with_retry = AsyncMock(side_effect=answer)
        result = await plugin.execute_tool(
            "find_intersection",
            {
                "intersections": [
                    "Huffman Rd & Old Seward Hwy",
                    "Lake Otis and Abbott",
                    "Foo St & Bar Ave",
                    "Tudor",
                ]
            },
        )
        assert result.success, result.error_message
        s = result.structured_content
        _valid(plugin, "find_intersection", s)
        assert [r["status"] for r in s["rows"]] == [
            "matched", "multiple", "not_found", "unreadable",
        ]
        assert s["rows"][0]["community_council"] == "Old Seward"
        assert s["rows"][0]["lon"] == -149.8633
        assert len(s["rows"][1]["places"]) == 2
        assert s["summary"] == {
            "requested": 4, "matched": 1, "multiple": 1,
            "not_found": 1, "unreadable": 1,
        }
        text = result.content[0]["text"]
        assert "Intersection lookup: 1 of 4 matched" in text
        # Three lookups for the three readable pairs, nothing for
        # "Tudor"; the pair not found gets a second look (since
        # 2026-12-29): each name on its own, then names like each.
        assert plugin._request_json_with_retry.await_count == 3 + 2 + 2

    @pytest.mark.asyncio
    async def test_one_refused_query_does_not_fail_the_others(self, plugin):
        def answer(url, method=None, data=None, params=None):
            if "FOO" in (data or {}).get("where", ""):
                raise RuntimeError("Unable to perform query")
            return {
                "features": [
                    _point(-149.73, 61.21, "Muldoon Rd", "DeBarr Rd")
                ]
            }

        plugin._request_json_with_retry = AsyncMock(side_effect=answer)
        result = await plugin.execute_tool(
            "find_intersection",
            {"intersections": ["DeBarr & Muldoon", "Foo St & Bar Ave"]},
        )
        assert result.success
        s = result.structured_content
        _valid(plugin, "find_intersection", s)
        assert s["rows"][0]["status"] == "matched"
        assert "Not looked up" in s["rows"][1]["note"]
        assert "search_incomplete" in [c["code"] for c in s["caveats"]]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("args", [{}, {"intersections": []}])
    async def test_nothing_to_look_up(self, plugin, args):
        result = await plugin.execute_tool("find_intersection", args)
        assert not result.success
        assert "intersections is required" in result.error_message

    @pytest.mark.asyncio
    async def test_too_many(self, plugin):
        result = await plugin.execute_tool(
            "find_intersection",
            {"intersections": ["A St & B St"] * 26},
        )
        assert not result.success
        assert "At most 25" in result.error_message


class TestCrossStreets:
    @pytest.mark.asyncio
    async def test_rows_get_their_nearest_intersections(self, plugin):
        serve(plugin, [row(632, "6TH", direction="W")])
        plugin._request_json_with_retry = AsyncMock(
            return_value={
                "features": [
                    _point(-149.8952, 61.2167, "G St", "W 6th Ave"),
                    _point(-149.8935, 61.2166, "W 6th Ave", "F St"),
                ]
            }
        )
        result = await plugin.execute_tool(
            "find_address",
            {"addresses": ["632 W 6th Ave"], "cross_streets": True},
        )
        s = result.structured_content
        _valid(plugin, "find_address", s)
        cross = s["rows"][0]["cross_streets"]
        assert cross[0]["streets"] == ["G St", "W 6th Ave"]
        assert cross[0]["distance_m"] <= cross[1]["distance_m"]
        sent = plugin._request_json_with_retry.await_args.kwargs["data"]
        assert sent["geometryType"] == "esriGeometryMultipoint"
        assert sent["distance"] == "250"
        assert "nearest intersections: G St & W 6th Ave" in (
            result.content[0]["text"]
        )

    @pytest.mark.asyncio
    async def test_off_by_default(self, plugin):
        serve(plugin, [row(632, "6TH", direction="W")])
        plugin._request_json_with_retry = AsyncMock()
        result = await plugin.execute_tool(
            "find_address", {"addresses": ["632 W 6th Ave"]}
        )
        assert "cross_streets" not in result.structured_content["rows"][0]
        plugin._request_json_with_retry.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_failure_keeps_the_addresses(self, plugin):
        serve(plugin, [row(632, "6TH", direction="W")])
        plugin._request_json_with_retry = AsyncMock(
            side_effect=RuntimeError("down")
        )
        result = await plugin.execute_tool(
            "find_address",
            {"addresses": ["632 W 6th Ave"], "cross_streets": True},
        )
        s = result.structured_content
        _valid(plugin, "find_address", s)
        assert s["summary"]["matched"] == 1
        assert "cross_streets_unavailable" in [
            c["code"] for c in s["caveats"]
        ]

    @pytest.mark.asyncio
    async def test_cross_streets_must_be_a_boolean(self, plugin):
        result = await plugin.execute_tool(
            "find_address",
            {"addresses": ["632 W 6th Ave"], "cross_streets": "yes"},
        )
        assert not result.success
        assert "cross_streets must be true or false" in result.error_message


# ── 2026-12-21: "traffic signals" searched again; no such layer ───────


class TestSignalsNotPublished:
    @pytest.mark.parametrize(
        "topic",
        ["traffic signals", "signal", "Traffic Lights", "stoplights"],
    )
    def test_signal_topics_get_the_note(self, topic):
        from plugins.anchorage_gis.plugin import AnchorageGISPlugin

        caveat = AnchorageGISPlugin._not_published_caveat(topic)
        assert caveat["code"] == "not_published"
        assert "no traffic signal layer" in caveat["message"]
        assert "find_intersection" in caveat["message"]

    @pytest.mark.parametrize("topic", ["street lights", "traffic", "trails"])
    def test_other_topics_do_not(self, topic):
        from plugins.anchorage_gis.plugin import AnchorageGISPlugin

        assert AnchorageGISPlugin._not_published_caveat(topic) is None


# ── 2026-12-21 speed review: a miss's two extra looks run together ────


class TestMissLooksRunTogether:
    @pytest.mark.asyncio
    async def test_street_ranges_do_not_wait_for_nearby_numbers(self, plugin):
        import asyncio

        serve(plugin, [])
        order = []
        fetch = plugin._address_fetch

        async def slow_fetch(url, clauses, **kw):
            near = any("BETWEEN" in c for c in clauses)
            if near:
                order.append("near start")
                await asyncio.sleep(0.05)
            rows = await fetch(url, clauses, **kw)
            if near:
                order.append("near end")
            return rows

        async def ranges(wanted):
            order.append("ranges start")
            await asyncio.sleep(0.01)
            order.append("ranges end")
            return {}

        plugin._address_fetch = slow_fetch
        plugin._street_range_points = ranges
        result = await plugin.execute_tool(
            "find_address", {"addresses": ["10500 C St"]}
        )
        (found,) = result.structured_content["rows"]
        assert found["status"] == "not_found"
        assert order == ["near start", "ranges start", "ranges end", "near end"]

    @pytest.mark.asyncio
    async def test_a_failed_nearby_look_does_not_leave_the_other_running(
        self, plugin
    ):
        import asyncio

        serve(plugin, [])
        state = {"cancelled": False}
        fetch = plugin._address_fetch

        async def failing_fetch(url, clauses, **kw):
            if any("BETWEEN" in c for c in clauses):
                await asyncio.sleep(0.01)
                raise RuntimeError("address layer failed")
            return await fetch(url, clauses, **kw)

        async def ranges(wanted):
            try:
                await asyncio.sleep(5)
            except asyncio.CancelledError:
                state["cancelled"] = True
                raise
            return {}

        plugin._address_fetch = failing_fetch
        plugin._street_range_points = ranges
        await plugin.execute_tool("find_address", {"addresses": ["10500 C St"]})
        await asyncio.sleep(0)
        assert state["cancelled"]


class TestLongEntriesAreRefused:
    """Security review 2026-12-21: the separator pattern cost the square
    of a run of spaces (10,000 spaces: 1.3 s), and no entry had a length
    limit."""

    def test_a_long_run_of_spaces_splits_quickly(self):
        import time

        from plugins.anchorage_gis.intersections import split_intersection

        start = time.perf_counter()
        assert split_intersection("A" + " " * 200_000 + "B") is None
        assert time.perf_counter() - start < 0.5

    def test_separators_still_split(self):
        from plugins.anchorage_gis.intersections import split_intersection

        for text in (
            "Huffman Rd & Old Seward Hwy",
            "Huffman Rd&Old Seward Hwy",
            "Huffman Rd and Old Seward Hwy",
            "Huffman Rd AT Old Seward Hwy",
            "Huffman Rd / Old Seward Hwy",
            "Huffman Rd @ Old Seward Hwy, Anchorage",
            "Huffman Rd  +  Old Seward Hwy",
        ):
            assert split_intersection(text) == (
                "Huffman Rd", "Old Seward Hwy"
            ), text
        assert split_intersection("Sand Lake Rd & Strawberry Rd") == (
            "Sand Lake Rd", "Strawberry Rd"
        )

    @pytest.mark.asyncio
    async def test_a_long_intersection_is_unreadable_not_parsed(
        self, plugin, monkeypatch
    ):
        import plugins.anchorage_gis.plugin as module

        seen = []
        real = module.split_intersection
        monkeypatch.setattr(
            module, "split_intersection",
            lambda text: seen.append(text) or real(text),
        )
        plugin._intersection_query = AsyncMock(return_value=[])
        long_entry = "A" + " " * plugin.ENTRY_MAX_CHARS + "& B"
        result = await plugin.execute_tool(
            "find_intersection",
            {"intersections": ["Huffman Rd & Old Seward Hwy", long_entry]},
        )
        assert result.success, result.error_message
        rows = result.structured_content["rows"]
        assert [r["status"] for r in rows] == ["not_found", "unreadable"]
        assert str(plugin.ENTRY_MAX_CHARS) in rows[1]["note"]
        assert len(rows[1]["input"]) < 50
        assert seen == ["Huffman Rd & Old Seward Hwy"]

    @pytest.mark.asyncio
    async def test_a_long_address_is_unreadable_and_the_rest_answered(
        self, plugin
    ):
        serve(plugin, [row(632, "6TH", direction="W")])
        long_entry = "700 " + "x" * plugin.ENTRY_MAX_CHARS + " Ave"
        result = await plugin.execute_tool(
            "find_address", {"addresses": ["632 W 6th Ave", long_entry]}
        )
        assert result.success, result.error_message
        rows = result.structured_content["rows"]
        assert [r["status"] for r in rows] == ["matched", "unreadable"]
        assert str(plugin.ENTRY_MAX_CHARS) in rows[1]["note"]
        assert len(rows[1]["input"]) < 50

    def test_the_schemas_state_the_limit(self, plugin):
        tools = {t.name: t for t in plugin.get_tools()}
        for name, key in (
            ("find_address", "addresses"),
            ("find_intersection", "intersections"),
        ):
            items = tools[name].input_schema["properties"][key]["items"]
            assert items["maxLength"] == AnchorageGISPlugin.ENTRY_MAX_CHARS
