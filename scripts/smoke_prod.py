"""Ad-hoc production smoke test for the Anchorage GIS MCP server.

Exercises the JSON-RPC surface and the core tool chain end-to-end
against the live Lambda. Read-only; paces calls to stay under the
API Gateway rate limit (5 rps) and WAF per-IP cap (300/5min).
"""

import json
import sys
import time
import urllib.error
import urllib.request

try:
    from jsonschema import ValidationError, validate

    HAVE_JSONSCHEMA = True
except ImportError:  # the smoke script also runs outside the venv
    HAVE_JSONSCHEMA = False

# Optional first argument overrides the target, e.g. the local server:
#   python scripts/smoke_prod.py http://localhost:8000/mcp
URL = (sys.argv[1] if len(sys.argv) > 1 else
       "https://622f4qcew8.execute-api.us-west-2.amazonaws.com/prod/mcp")
_id = 0
PASS = "PASS"
FAIL = "FAIL"
results = []


def rpc(method, params=None):
    global _id
    _id += 1
    payload = {"jsonrpc": "2.0", "id": _id, "method": method}
    if params is not None:
        payload["params"] = params
    req = urllib.request.Request(
        URL,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=60) as r:
        body = json.loads(r.read().decode())
    time.sleep(0.4)  # pace under 5 rps
    return body


def call_tool(name, args):
    return rpc("tools/call", {"name": f"anchorage_gis__{name}", "arguments": args})


def text_of(resp):
    return resp["result"]["content"][0]["text"]


def check(label, ok, detail=""):
    results.append((label, ok))
    mark = PASS if ok else FAIL
    print(f"[{mark}] {label}" + (f" -- {detail}" if detail else ""))


# Advertised outputSchemas (filled from tools/list) and the structured
# results of the discovery tools, validated together after section 16.
schemas = {}
structured_seen = []


def keep_structured(name, resp):
    structured_seen.append(
        (name, resp.get("result", {}).get("structuredContent"))
    )


# 1. ping
# The spec defines the ping result as an empty object -- the liveness signal
# is the successful response itself, not its body.
try:
    r = rpc("ping")
    check("ping", r.get("result") == {} and "error" not in r, str(r.get("result")))
except Exception as e:
    check("ping", False, repr(e))

# 2. initialize
try:
    r = rpc(
        "initialize",
        {"protocolVersion": "2025-03-26", "capabilities": {},
         "clientInfo": {"name": "smoke", "version": "1.0"}},
    )
    si = r["result"]["serverInfo"]
    pv = r["result"]["protocolVersion"]
    # serverInfo now reports the configured name (was hardcoded "opencontext"),
    # and the server echoes the client's requested protocol version.
    check(
        "initialize",
        si["name"] == "Anchorage GIS MCP" and pv == "2025-03-26",
        json.dumps({"serverInfo": si, "protocolVersion": pv}),
    )
except Exception as e:
    check("initialize", False, repr(e))

# 3. tools/list
try:
    r = rpc("tools/list")
    tools = [t["name"] for t in r["result"]["tools"]]
    check(
        "tools/list",
        len(tools) == 19
        and "anchorage_gis__footprint_for_parcel" in tools
        and "anchorage_gis__find_address" in tools
        and "anchorage_gis__find_intersection" in tools,
        f"{len(tools)} tools",
    )
    schemas = {
        t["name"].split("__", 1)[-1]: t.get("outputSchema")
        for t in r["result"]["tools"]
    }
    missing = sorted(n for n, s in schemas.items() if not s)
    check(
        "every tool declares an outputSchema",
        bool(schemas) and not missing,
        f"missing: {missing}" if missing else f"{len(schemas)} tools",
    )
except Exception as e:
    check("tools/list", False, repr(e))

# 4. find_gis_content (discovery)
try:
    r = call_tool("find_gis_content", {"topic": "parks", "limit": 6})
    keep_structured("find_gis_content", r)
    t = text_of(r)
    check("find_gis_content(parks)", "ID:" in t, f"{len(t)} chars")
except Exception as e:
    check("find_gis_content(parks)", False, repr(e))

# 5. search_spatial_layers -> grab a Feature Service id
fs_id = None
try:
    r = call_tool(
        "search_spatial_layers",
        {"query": "parks", "layer_type": "layers", "limit": 8},
    )
    keep_structured("search_spatial_layers", r)
    import re
    t = text_of(r)
    m = re.search(r"_Feature Service_\s*--\s*ID: `([0-9a-f]{32})`", t)
    fs_id = m.group(1) if m else None
    check("search_spatial_layers", fs_id is not None, f"picked {fs_id}")
except Exception as e:
    check("search_spatial_layers", False, repr(e))

# 6. get_item_details
if fs_id:
    try:
        r = call_tool("get_item_details", {"item_id": fs_id})
        keep_structured("get_item_details", r)
        t = text_of(r)
        check("get_item_details", "ID:" in t and "Type:" in t, f"{len(t)} chars")
    except Exception as e:
        check("get_item_details", False, repr(e))

# 7. get_layer_schema -> capture a field name
field = None
try:
    r = call_tool("get_layer_schema", {"item_id": fs_id})
    keep_structured("get_layer_schema", r)
    t = text_of(r)
    import re
    # schema lists fields; grab a plausible text field name
    names = re.findall(r"`([A-Za-z][A-Za-z0-9_]{2,})`", t)
    field = next((n for n in names if n not in ("OBJECTID", "Shape")), None)
    check("get_layer_schema", bool(names), f"field sample: {field}")
except Exception as e:
    check("get_layer_schema", False, repr(e))

# 8. query_data count (limit=1 -> TOTAL COUNT)
try:
    r = call_tool("query_data", {"item_id": fs_id, "limit": 1})
    t = text_of(r)
    check("query_data count", "TOTAL COUNT" in t, t.split("\n")[3][:80] if len(t.split("\n")) > 3 else t[:80])
except Exception as e:
    check("query_data count", False, repr(e))

# 9. query_data listing (limit=3)
try:
    r = call_tool("query_data", {"item_id": fs_id, "limit": 3})
    t = text_of(r)
    ok = "Record 1:" in t and "results above are a sample" not in t
    check("query_data listing (no stale reminder)", ok,
          "trimmed reminder absent" if ok else "stale text present")
except Exception as e:
    check("query_data listing (no stale reminder)", False, repr(e))

# 10. get_distinct_values
if field:
    try:
        r = call_tool("get_distinct_values", {"item_id": fs_id, "field": field, "limit": 10})
        t = text_of(r)
        check("get_distinct_values", "isError" not in r.get("result", {}), f"field={field}")
    except Exception as e:
        check("get_distinct_values", False, repr(e))

# 11. spatial_query_point on a polygon layer (Park Land), point in Anchorage
try:
    r = call_tool(
        "spatial_query_point",
        {"item_id": "466c5b7adafe4468aebcc29347e8c84e", "lon": -149.85, "lat": 61.19},
    )
    t = text_of(r)
    check("spatial_query_point", bool(t), t.split("\n")[0][:80])
except Exception as e:
    check("spatial_query_point", False, repr(e))

# 12. error handling: query a viewer (Web Mapping App) -> graceful, actionable error
try:
    r = call_tool("query_data", {"item_id": "b4c05a8ee42d4d44b8c6eb27b5d0158f", "limit": 2})
    t = text_of(r)
    ok = "not a queryable" in t and "find_gis_content" in t
    check("error handling (viewer rejected gracefully)", ok, t[:80])
except Exception as e:
    check("error handling (viewer rejected gracefully)", False, repr(e))

# 13. error handling: bad field -> 'did you mean' / schema recovery hint
try:
    r = call_tool("query_data", {"item_id": fs_id, "where": "Nonexistent_Field='x'"})
    t = text_of(r)
    ok = ("get_layer_schema" in t) or ("does not exist" in t) or ("CASE-SENSITIVE" in t)
    check("error handling (bad field -> recovery hint)", ok, t[:90])
except Exception as e:
    check("error handling (bad field -> recovery hint)", False, repr(e))
# -- regression checks for previously-broken behaviours ----------------
# Each of these was a live bug that is now fixed. They assert on stable
# aggregates (bucket counts, record counts) rather than OBJECTIDs:
# Streets_Hosted was republished in April and its OBJECTIDs shifted by
# ~236k, so a test pinned to them would have rotted silently.

PARK_FACILITIES = "98d46bfe15a046b99645b6d6b32f5d59"   # POINT layer
COMMUNITY_COUNCIL = "934783d347ee4df5a0c12bd2d0339045"
STREETS = "9072014f74064419b0641bfc701f0ebd"           # POLYLINE layer
ASSEMBLY = "8e4f3735298f45fd9d31b99bddae4563"
PROPERTY_INFO = "57d6ff611f444d75a1bf2b4a1d340163"

# 14. spatial_query_polygon against a POINT target via filter_item_id
try:
    r = call_tool("spatial_query_polygon", {
        "item_id": PARK_FACILITIES,
        "filter_item_id": COMMUNITY_COUNCIL,
        "filter_where": "COUNCIL='Downtown'",
        "limit": 5,
    })
    t = text_of(r)
    ok = not r.get("result", {}).get("isError") and "No features" not in t
    check("regression: point-layer target via filter_item_id", ok, t[:80])
except Exception as e:
    check("regression: point-layer target via filter_item_id", False, repr(e))

# 15. the same, via inline filter_geometry (a separate code path)
try:
    r = call_tool("spatial_query_polygon", {
        "item_id": PARK_FACILITIES,
        "filter_geometry": {
            "type": "Polygon",
            "coordinates": [[[-149.92, 61.20], [-149.92, 61.23],
                             [-149.85, 61.23], [-149.85, 61.20],
                             [-149.92, 61.20]]],
        },
        "limit": 5,
    })
    t = text_of(r)
    ok = not r.get("result", {}).get("isError") and "No features" not in t
    check("regression: point-layer target via inline geometry", ok, t[:80])
except Exception as e:
    check("regression: point-layer target via inline geometry", False, repr(e))

# 16. search_layers_by_field with no service_keyword
try:
    r = call_tool("search_layers_by_field", {"field_keyword": "COUNCIL"})
    keep_structured("search_layers_by_field", r)
    t = text_of(r)
    check("regression: search_layers_by_field without service_keyword",
          "CommunityCouncil" in t, t[:80])
except Exception as e:
    check("regression: search_layers_by_field without service_keyword",
          False, repr(e))

# 16b. the discovery tools' structured results conform to the schemas
# the server itself advertised (they were prose-only before 1.3.0).
try:
    problems = []
    for name, sc in structured_seen:
        if sc is None:
            problems.append(f"{name}: no structuredContent")
        elif HAVE_JSONSCHEMA and schemas.get(name):
            try:
                validate(sc, schemas[name])
            except ValidationError as ve:
                problems.append(f"{name}: {ve.message[:60]}")
    seen = sorted({n for n, _ in structured_seen})
    check(
        "discovery tools return conforming structuredContent",
        len(seen) == 5 and not problems,
        "; ".join(problems) if problems else (
            ", ".join(seen)
            + ("" if HAVE_JSONSCHEMA else " (jsonschema absent: presence only)")
        ),
    )
except Exception as e:
    check("discovery tools return conforming structuredContent", False,
          repr(e))

# 17. aggregate_by_polygon with a POLYLINE source
try:
    r = call_tool("aggregate_by_polygon", {
        "source_item_id": STREETS,
        "aggregation_item_id": ASSEMBLY,
        "group_by_field": "ASSEMBLY_SECTION",
    })
    sc = r.get("result", {}).get("structuredContent") or {}
    summ = sc.get("summary", {})
    # The regression was that a POLYLINE source failed outright. Assert
    # the invariants that prove it works -- every source feature bucketed,
    # at least one bucket -- rather than an exact bucket count. Bucket
    # count depends entirely on how source_where narrows the query, so
    # pinning it would make this test a scope assertion, not a
    # capability one.
    ok = (
        not r.get("result", {}).get("isError")
        and summ.get("unmatched") == 0
        and (summ.get("buckets") or 0) >= 1
        and (summ.get("source_features") or 0) > 0
    )
    check("regression: polyline source aggregation", ok,
          f"buckets={summ.get('buckets')} unmatched={summ.get('unmatched')} "
          f"source={summ.get('source_features')}")
except Exception as e:
    check("regression: polyline source aggregation", False, repr(e))

# 18. UNION inside a string literal must not trip the WHERE sanitizer
try:
    r = call_tool("query_data", {
        "item_id": PROPERTY_INFO,
        "where": "Parcel_Address LIKE '%UNION%'",
        "out_fields": "Parcel_ID,Parcel_Address",
        "limit": 10,
    })
    t = text_of(r)
    ok = "Forbidden keyword" not in t and not r.get("result", {}).get("isError")
    check("regression: UNION inside a string literal allowed", ok, t[:80])
except Exception as e:
    check("regression: UNION inside a string literal allowed", False, repr(e))

# 19. the assessor-trap banner fires on PropertyInformation_Hosted
try:
    r = call_tool("query_data", {"item_id": PROPERTY_INFO, "limit": 1})
    t = text_of(r)
    check("assessor trap banner present", "ASSESSOR DATA TRAPS" in t, t[:70])
except Exception as e:
    check("assessor trap banner present", False, repr(e))

# 19a. find_address: an address as people write it -> point + districts
try:
    r = call_tool("find_address", {"addresses": [
        "632 West 6th Avenue, Anchorage, AK 99501",
        "1 Nosuchstreet Ln",
    ]})
    sc = r.get("result", {}).get("structuredContent") or {}
    rows = sc.get("rows") or [{}, {}]
    hall = rows[0]
    ok = (
        hall.get("status") == "matched"
        and hall.get("community_council") == "Downtown"
        and isinstance(hall.get("lon"), float)
        and bool(hall.get("parcel_id"))
        and rows[1].get("status") == "not_found"
        and sc.get("summary", {}).get("matched") == 1
    )
    check("find_address: City Hall matched, a bogus street is not", ok,
          json.dumps(hall)[:120])
except Exception as e:
    check("find_address: City Hall matched, a bogus street is not", False,
          repr(e))

# 19a2. find_intersection and find_address cross_streets (2026-12-16)
try:
    r = call_tool("find_intersection", {"intersections": [
        "Huffman Rd & Old Seward Hwy",
        "Tudor",
    ]})
    sc = r.get("result", {}).get("structuredContent") or {}
    rows = sc.get("rows") or [{}, {}]
    ok = (
        rows[0].get("status") == "matched"
        and rows[0].get("community_council") == "Old Seward/Oceanview"
        and isinstance(rows[0].get("lon"), float)
        and rows[1].get("status") == "unreadable"
    )
    check("find_intersection: Huffman & Old Seward matched", ok,
          json.dumps(rows[0])[:120])
except Exception as e:
    check("find_intersection: Huffman & Old Seward matched", False, repr(e))
# 19a3. A name written as one word, a local name, and a pair that does
# not meet (log review 2026-12-29)
try:
    r = call_tool("find_intersection", {"intersections": [
        "DeArmoun Rd & Old Seward Hwy",
        "Tudor & New Seward Hwy",
        "Tudor & Glenn Hwy",
    ]})
    sc = r.get("result", {}).get("structuredContent") or {}
    rows = sc.get("rows") or [{}, {}, {}]
    ok = (
        rows[0].get("status") == "matched"
        and rows[1].get("status") == "matched"
        and rows[2].get("status") == "not_found"
        and "Both streets are on file" in (rows[2].get("note") or "")
    )
    check("find_intersection: DeArmoun, New Seward, a pair that never meets",
          ok, json.dumps([x.get("status") for x in rows]))
except Exception as e:
    check("find_intersection: DeArmoun, New Seward, a pair that never meets",
          False, repr(e))
# 19a3b. A wrong direction and the land bank by its full name (log
# review 2026-12-30)
try:
    r = call_tool("find_intersection", {"intersections": [
        "W Dimond Blvd & Old Seward Hwy",
    ]})
    sc = r.get("result", {}).get("structuredContent") or {}
    first = (sc.get("rows") or [{}])[0]
    streets = ((first.get("places") or [{}])[0]).get("streets") or []
    r = call_tool("find_gis_content", {"topic": "heritage land bank"})
    sc = r.get("result", {}).get("structuredContent") or {}
    titles = [i.get("title") for i in sc.get("items") or []]
    r = call_tool("search_spatial_layers", {"query": "police beat"})
    sc = r.get("result", {}).get("structuredContent") or {}
    codes = [c.get("code") for c in sc.get("caveats") or []]
    ok = (
        "not_published" in codes
        and first.get("status") == "matched"
        and "E Dimond Blvd" in streets
        and "another direction" in (first.get("note") or "")
        and "RealEstate_HLB_Parcels_Hosted" in titles
    )
    check("W Dimond & Old Seward found on E Dimond; land bank finds HLB",
          ok, json.dumps([first.get("status"), streets, titles[:3]])[:160])
except Exception as e:
    check("W Dimond & Old Seward found on E Dimond; land bank finds HLB",
          False, repr(e))
# 19a4. A direction is not offered as the street named for that letter
# (log review 2026-12-29: "1300 E ST" for 1300 E 15th Ave)
try:
    r = call_tool("find_address", {"addresses": ["1300 E 15th Ave"]})
    sc = r.get("result", {}).get("structuredContent") or {}
    first = (sc.get("rows") or [{}])[0]
    ok = (
        first.get("status") in ("matched", "not_found")
        and "1300 E ST" not in (first.get("candidates") or [])
    )
    check("find_address: 1300 E 15th Ave is not offered 1300 E ST", ok,
          json.dumps(first)[:160])
except Exception as e:
    check("find_address: 1300 E 15th Ave is not offered 1300 E ST",
          False, repr(e))
try:
    r = call_tool("find_address", {
        "addresses": ["632 W 6th Ave"], "cross_streets": True,
    })
    sc = r.get("result", {}).get("structuredContent") or {}
    cross = ((sc.get("rows") or [{}])[0]).get("cross_streets") or []
    ok = bool(cross) and "W 6th Ave" in cross[0].get("streets", [])
    check("find_address cross_streets: nearest is on W 6th Ave", ok,
          json.dumps(cross)[:120])
except Exception as e:
    check("find_address cross_streets: nearest is on W 6th Ave", False,
          repr(e))

# 19b. layer_index reaches a layer other than 0, and the default says
# which layers it did not read
SCHOOLS = "2de9048dd9434d1cbd1a91d66c6d3593"  # points + 3 area layers
try:
    r0 = call_tool("query_data", {"item_id": SCHOOLS, "limit": 1})
    r1 = call_tool("spatial_query_point", {
        "item_id": SCHOOLS, "layer_index": 1,
        "lon": -149.8632, "lat": 61.2176,
    })
    codes = [
        c.get("code")
        for c in (r0.get("result", {}).get("structuredContent") or {})
        .get("caveats", [])
    ]
    ok = "other_layers" in codes and "School_Name" in text_of(r1)
    check("layer_index: attendance area found; default names the others",
          ok, f"caveats={codes}")
except Exception as e:
    check("layer_index: attendance area found; default names the others",
          False, repr(e))


# 19b2. get_layer_schema, with no layer chosen, names the other layers
try:
    r = call_tool("get_layer_schema", {"item_id": SCHOOLS})
    caveats = (r.get("result", {}).get("structuredContent") or {}).get(
        "caveats", []
    )
    ok = bool(caveats) and caveats[0].get("code") == "other_layers"
    check("get_layer_schema: default layer names the others", ok,
          f"caveats={[c.get('code') for c in caveats]}")
except Exception as e:
    check("get_layer_schema: default layer names the others", False, repr(e))


# 19b3. a topic the portal does not publish says so
try:
    r = call_tool("find_gis_content", {"topic": "traffic signals"})
    codes = [
        c.get("code")
        for c in (r.get("result", {}).get("structuredContent") or {})
        .get("caveats", [])
    ]
    check("find_gis_content: traffic signals -> not_published",
          "not_published" in codes, f"caveats={codes}")
except Exception as e:
    check("find_gis_content: traffic signals -> not_published",
          False, repr(e))


# 19b4. matches that show the topic come before the ones the portal
# matched on text inside the item
try:
    r = call_tool("find_gis_content", {"topic": "schools"})
    sc = r.get("result", {}).get("structuredContent") or {}
    titles = [i.get("title", "") for i in sc.get("items", [])]
    hidden = [
        c for c in sc.get("caveats", [])
        if c.get("code") == "matched_inside_item"
    ]
    ok = bool(titles) and "school" in titles[0].lower() and all(
        t not in titles[:2] for t in (hidden[0]["message"].split(": ", 1)[-1]
                                      .rstrip(".").split("; ") if hidden else [])
    )
    check("find_gis_content: schools lists school layers first", ok,
          f"first={titles[:2]} hidden={hidden[0]['count'] if hidden else 0}")
except Exception as e:
    check("find_gis_content: schools lists school layers first",
          False, repr(e))


# 19c. the two-layer tools reach a layer other than 0: addresses on one
# street counted per elementary attendance area (layer 1 of SCHOOLS,
# whose layer 0 is the school points)
try:
    r = call_tool("aggregate_by_polygon", {
        "source_item_id": "b00764a35800462fb337177ccbc352a2",
        "source_where": "STREET_NAME='LAKE OTIS'",
        "aggregation_item_id": SCHOOLS,
        "aggregation_layer_index": 1,
        "group_by_field": "School_Name",
    })
    summ = (r.get("result", {}).get("structuredContent") or {}).get(
        "summary", {}
    )
    ok = (
        not r.get("result", {}).get("isError")
        and (summ.get("buckets") or 0) >= 2
        and (summ.get("source_features") or 0) > 100
    )
    check("aggregation_layer_index: addresses per attendance area", ok,
          f"buckets={summ.get('buckets')} "
          f"source={summ.get('source_features')}"
          if ok else json.dumps(r)[:300])
except Exception as e:
    check("aggregation_layer_index: addresses per attendance area",
          False, repr(e))

# 19d. count_by_field: parcels per zoning district in one call, and the
# largest group agrees with an independent count
try:
    r = call_tool("count_by_field", {
        "item_id": PROPERTY_INFO,
        "group_by": "Zoning_District",
        "where": "Grid_Map LIKE 'SW15%'",
        "limit": 5,
    })
    sc = r.get("result", {}).get("structuredContent") or {}
    top = (sc.get("rows") or [{}])[0]
    zone = (top.get("values") or {}).get("Zoning_District")
    r2 = call_tool("query_data", {
        "item_id": PROPERTY_INFO,
        "where": f"Grid_Map LIKE 'SW15%' AND Zoning_District='{zone}'",
        "limit": 1,
    })
    independent = (
        (r2.get("result", {}).get("structuredContent") or {})
        .get("summary", {}).get("total_count")
    )
    ok = (
        not r.get("result", {}).get("isError")
        and (sc.get("summary", {}).get("groups") or 0) >= 5
        and top.get("count") == independent
    )
    check("count_by_field: parcels per zone match a direct count", ok,
          f"{zone}={top.get('count')} direct={independent}"
          if ok else json.dumps(r)[:300])
except Exception as e:
    check("count_by_field: parcels per zone match a direct count",
          False, repr(e))

# 19e. spatial_query_point with a distance works on a LINE layer, and
# without one says how to ask
try:
    near = call_tool("spatial_query_point", {
        "item_id": STREETS, "lon": -149.8632, "lat": 61.2176,
        "distance": 300, "units": "feet", "limit": 50,
    })
    bare = call_tool("spatial_query_point", {
        "item_id": STREETS, "lon": -149.8632, "lat": 61.2176,
    })
    nsc = near.get("result", {}).get("structuredContent") or {}
    ok = (
        not near.get("result", {}).get("isError")
        and (nsc.get("summary", {}).get("returned") or 0) >= 1
        and "within_distance" in [c.get("code") for c in nsc.get("caveats", [])]
        and bare.get("result", {}).get("isError")
        and "distance" in text_of(bare)
    )
    check("spatial_query_point distance: streets within 300 ft", ok,
          f"returned={nsc.get('summary', {}).get('returned')}"
          if ok else json.dumps(near)[:300])
except Exception as e:
    check("spatial_query_point distance: streets within 300 ft",
          False, repr(e))

# 19f. a topic the catalog files under another word finds it
try:
    r = call_tool("find_gis_content", {"topic": "landmarks"})
    sc = r.get("result", {}).get("structuredContent") or {}
    titles = [i.get("title") for i in sc.get("items", [])]
    ok = (
        "topic_synonym" in [c.get("code") for c in sc.get("caveats", [])]
        and "HistoricSites_Hosted" in titles
    )
    check("find_gis_content: 'landmarks' finds the historic sites layer",
          ok, f"{len(titles)} items" if ok else json.dumps(titles)[:300])
except Exception as e:
    check("find_gis_content: 'landmarks' finds the historic sites layer",
          False, repr(e))


# -- modern era (MCP 2026-07-28, stateless, per-request _meta) ------------
# Everything above rides the legacy initialize handshake. claude.ai and
# Claude Code open with this era instead, so a regression here is invisible
# to the legacy checks yet breaks every real session.

MODERN = "2026-07-28"
MODERN_META = {
    "io.modelcontextprotocol/protocolVersion": MODERN,
    "io.modelcontextprotocol/clientInfo": {"name": "smoke", "version": "1.0"},
    "io.modelcontextprotocol/clientCapabilities": {},
}


def raw_post(payload, extra_headers=None, http_method="POST"):
    """POST and return (status, parsed body or None) without raising on 4xx."""
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    headers.update(extra_headers or {})
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(URL, data=data, headers=headers, method=http_method)
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            status, raw = r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        status, raw = e.code, e.read().decode()
    time.sleep(0.4)
    try:
        return status, json.loads(raw) if raw else None
    except json.JSONDecodeError:
        return status, raw


def modern(method, params=None, rid=None, name=None, version=MODERN):
    global _id
    _id += 1
    params = dict(params or {})
    params["_meta"] = {**MODERN_META, "io.modelcontextprotocol/protocolVersion": version}
    headers = {"MCP-Protocol-Version": version, "Mcp-Method": method}
    if name:
        headers["Mcp-Name"] = name
    return raw_post(
        {"jsonrpc": "2.0", "id": rid if rid is not None else _id,
         "method": method, "params": params},
        headers,
    )


# 20. server/discover: the modern replacement for initialize
try:
    status, r = modern("server/discover")
    res = r.get("result", {})
    ok = (
        status == 200
        and res.get("supportedVersions", [None])[0] == MODERN
        and "2025-03-26" in res.get("supportedVersions", [])
        and res.get("resultType") == "complete"
        and res.get("cacheScope") == "public"
        and isinstance(res.get("ttlMs"), int)
        and res.get("_meta", {}).get("io.modelcontextprotocol/serverInfo", {}).get("name")
        == "Anchorage GIS MCP"
        and bool(res.get("instructions"))
    )
    check("modern: server/discover", ok,
          f"status={status} versions={res.get('supportedVersions')}")
except Exception as e:
    check("modern: server/discover", False, repr(e))

# 20b. serverInfo.websiteUrl (config `server_website_url`) is revision-
# gated: present for 2026-07-28 and 2025-11-25 (the revision that added it
# to Implementation), absent for older sessions. Check 2 initializes at
# 2025-03-26, so without this nothing would notice the field going missing.
WEBSITE_URL = "https://github.com/codeforanchorage/anchorage-gis-mcp"
try:
    _, r = modern("server/discover")
    modern_url = (r.get("result", {}).get("_meta", {})
                  .get("io.modelcontextprotocol/serverInfo", {})
                  .get("websiteUrl"))
    init_info = {}
    for v in ("2025-11-25", "2025-06-18"):
        init_info[v] = rpc(
            "initialize",
            {"protocolVersion": v, "capabilities": {},
             "clientInfo": {"name": "smoke", "version": "1.0"}},
        )["result"]["serverInfo"]
    ok = (
        modern_url == WEBSITE_URL
        and init_info["2025-11-25"].get("websiteUrl") == WEBSITE_URL
        and "websiteUrl" not in init_info["2025-06-18"]
    )
    check("serverInfo.websiteUrl revision-gated", ok,
          f"modern={modern_url} "
          f"2025-11-25={init_info['2025-11-25'].get('websiteUrl')} "
          f"2025-06-18={init_info['2025-06-18'].get('websiteUrl')}")
except Exception as e:
    check("serverInfo.websiteUrl revision-gated", False, repr(e))

# 21. tools/list carries the CacheableResult hints and resultType
try:
    status, r = modern("tools/list")
    res = r.get("result", {})
    names = [t["name"] for t in res.get("tools", [])]
    ok = (
        status == 200
        and len(names) == 19
        and res.get("resultType") == "complete"
        and res.get("ttlMs") == 300_000
        and res.get("cacheScope") == "public"
        and all("title" in t and "annotations" in t for t in res.get("tools", []))
    )
    check("modern: tools/list cache hints + titles", ok,
          f"status={status} n={len(names)} ttlMs={res.get('ttlMs')}")
    # Deterministic order (spec SHOULD): a second listing must match.
    status2, r2 = modern("tools/list")
    names2 = [t["name"] for t in r2.get("result", {}).get("tools", [])]
    check("modern: tools/list order is deterministic", names == names2,
          "identical" if names == names2 else "order differs between calls")
except Exception as e:
    check("modern: tools/list cache hints + titles", False, repr(e))

# 22. tools/call with mirrored Mcp-Name header; result stamped resultType
try:
    tool = "anchorage_gis__find_gis_content"
    status, r = modern(
        "tools/call", {"name": tool, "arguments": {"topic": "trails", "limit": 3}},
        name=tool,
    )
    res = r.get("result", {})
    ok = (
        status == 200
        and res.get("resultType") == "complete"
        and not res.get("isError")
        and "ID:" in res["content"][0]["text"]
        and "io.modelcontextprotocol/serverInfo" in res.get("_meta", {})
    )
    check("modern: tools/call find_gis_content", ok, f"status={status}")
except Exception as e:
    check("modern: tools/call find_gis_content", False, repr(e))

# 23. ping is gone in this era: 404 + -32601, not a silent {}
try:
    status, r = modern("ping")
    ok = status == 404 and r["error"]["code"] == -32601
    check("modern: ping -> 404/-32601", ok, f"status={status} body={json.dumps(r)[:80]}")
except Exception as e:
    check("modern: ping -> 404/-32601", False, repr(e))

# 24. unsupported version -> 400 / -32022 listing what we serve, id echoed
try:
    status, r = modern("tools/list", rid=4242, version="2099-01-01")
    err = r.get("error", {})
    ok = (
        status == 400
        and err.get("code") == -32022
        and err.get("data", {}).get("requested") == "2099-01-01"
        and MODERN in err.get("data", {}).get("supported", [])
        and r.get("id") == 4242
    )
    check("modern: unsupported version -> 400/-32022 (id echoed)", ok,
          f"status={status} id={r.get('id')} code={err.get('code')}")
except Exception as e:
    check("modern: unsupported version -> 400/-32022 (id echoed)", False, repr(e))

# 25. header/body disagreement -> 400 / -32020 HeaderMismatch
try:
    status, r = raw_post(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/list",
         "params": {"_meta": MODERN_META}},
        {"MCP-Protocol-Version": MODERN, "Mcp-Method": "ping"},
    )
    ok = status == 400 and r["error"]["code"] == -32020
    check("modern: header mismatch -> 400/-32020", ok, f"status={status}")
except Exception as e:
    check("modern: header mismatch -> 400/-32020", False, repr(e))

# 26. missing clientCapabilities -> malformed, 400 / -32602
try:
    status, r = raw_post(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/list",
         "params": {"_meta": {"io.modelcontextprotocol/protocolVersion": MODERN}}},
        {"MCP-Protocol-Version": MODERN, "Mcp-Method": "tools/list"},
    )
    ok = status == 400 and r["error"]["code"] == -32602
    check("modern: missing clientCapabilities -> 400/-32602", ok, f"status={status}")
except Exception as e:
    check("modern: missing clientCapabilities -> 400/-32602", False, repr(e))

# 27. transport hygiene: GET is 405 (no standalone SSE stream in 2026-07-28),
#     a disallowed Origin is 403
try:
    status, _ = raw_post(None, {"Accept": "text/event-stream"}, http_method="GET")
    check("transport: GET /mcp -> 405", status == 405, f"status={status}")
    status, _ = raw_post({"jsonrpc": "2.0", "id": 1, "method": "ping"},
                         {"Origin": "https://evil.example"})
    check("transport: bad Origin -> 403", status == 403, f"status={status}")
except Exception as e:
    check("transport hygiene", False, repr(e))


print("\n=== SUMMARY ===")
n_pass = sum(1 for _, ok in results if ok)
print(f"{n_pass}/{len(results)} checks passed")
sys.exit(0 if n_pass == len(results) else 1)
