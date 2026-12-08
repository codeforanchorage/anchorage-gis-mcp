# Anchorage GIS MCP

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](https://opensource.org/licenses/MIT)
[![Python 3.14](https://img.shields.io/badge/python-3.14-blue.svg)](https://www.python.org/downloads/)
[![MCP Compatible](https://img.shields.io/badge/MCP-Compatible-green.svg)](https://modelcontextprotocol.io/)

A [Model Context Protocol](https://modelcontextprotocol.io/) server that
lets an AI assistant answer questions from the Municipality of Anchorage's
public GIS data: parcels, zoning, community councils, parks, trails, flood
zones, addresses and several hundred other layers on the
[MOA ArcGIS portal](https://muniorg.maps.arcgis.com/apps/instant/filtergallery/index.html?appid=4dac7569f1cc4beb9f22ce168c899a30).

Every tool is read-only. The server holds no data of its own: each call
queries the Municipality's public ArcGIS services and returns what they
publish.

---

## Connect

Server URL:

```
https://anchorage-gis.codeforanchorage.org/mcp
```

**Claude (claude.ai or Claude Desktop)**

1. Go to **Settings** → **Connectors** (or **Customize** → **Connectors**
   on claude.ai).
2. Click **Add custom connector**.
3. Enter a name (for example "Anchorage GIS") and the URL above.

**Claude Code**

```bash
claude mcp add --transport http anchorage-gis https://anchorage-gis.codeforanchorage.org/mcp
```

Any other client that speaks MCP over Streamable HTTP can use the same URL.

The server is shared and rate-limited. It is meant for conversational use,
not bulk download; for bulk data, use the ArcGIS services directly.

---

## What you can ask

- "Which community council and Assembly district is 632 W 6th Ave in?"
- "What is the zoning at this address, and what flood zone is it in?"
- "How many parcels are zoned R-2M?"
- "How many address points are within half a mile of a park?"
- "What share of parcel 012-152-08 is covered by buildings, and how much
  more footprint does its zoning allow?"
- "Which parcels are split between two zoning districts?"

---

## Tools

| Tool | What it does |
| --- | --- |
| `find_gis_content` | Start here. Searches the portal for maps, apps and datasets on a topic. |
| `browse_gallery` | Browses the curated public gallery of maps, dashboards and apps. |
| `search_spatial_layers` | Searches for the underlying data layers rather than viewers. |
| `get_item_details` | Full details for one item: description, tags, owner, dates, extent. |
| `get_layer_schema` | Field names, types, aliases and coded values for a layer. |
| `get_distinct_values` | The distinct values in a field, to confirm exact codes before filtering. |
| `count_by_field` | Records per value of a field (or two, as a cross-tab), with the total, in one call. |
| `search_layers_by_field` | Finds layers that have a field with a given name. |
| `query_data` | Records and counts from a layer, with a WHERE filter. |
| `find_parcel` | Looks up a parcel in any of the four MOA parcel-number formats. |
| `find_address` | Up to 50 street addresses to their point, community council, Assembly and legislative districts, ZIP and parcel number. |
| `spatial_query_point` | Which polygons contain a point (zone, district, flood zone). |
| `spatial_query_polygon` | Features inside, or within a distance of, a polygon. |
| `filter_by_polygon` | Records from one layer that fall inside named polygons of another. |
| `aggregate_by_polygon` | Counts and sums of one layer grouped by the polygons of another. |
| `coverage_by_polygon` | Share of each polygon covered by another layer (bulk lot coverage). |
| `find_features_spanning_classifications` | Features crossing a boundary, such as split-zoned parcels. |
| `footprint_for_parcel` | Building lot coverage and footprint headroom for one parcel. |

---

## Limits to know

- **It is not a legal or survey record.** Results are what the GIS layers
  publish. Parcel lines, zoning and assessment values should be confirmed
  with the Municipality before anyone relies on them.
- **Lot-coverage caps are a snapshot.** `footprint_for_parcel` compares
  against a copy of AMC Table 21.06-1 held in the code, for residential
  districts in the Anchorage Bowl. Chugiak-Eagle River and Girdwood
  districts get no cap. Setbacks, height and the ADU floor-area limit are
  separate constraints it does not check.
- **Tools report caveats.** Capped fetches, partial layer coverage, small
  samples and known traps in the assessor data come back with the result.
  They are part of the answer.
- **A single call has about 25 seconds.** Very large spatial joins may be
  refused or cut short, and say so.

---

## Run it locally

Requires Python 3.14 and [uv](https://docs.astral.sh/uv/).

```bash
uv sync --extra dev
uv run python scripts/local_server.py      # http://localhost:8000/mcp
uv run pytest tests/ -n auto
uv run ruff check plugins/ tests/
```

On Windows, set `PYTHONIOENCODING=utf-8` before starting the local server.

Do not run `ruff format` on the repository: the source is hand-wrapped and
a wholesale format buries real changes.

---

## How it is built

This repository is a fork of
[OpenContext](https://github.com/CityOfBoston/OpenContext), the MCP
framework for civic data from the City of Boston Department of Innovation
and Technology (original author: Srihari Raman). One fork runs one server.

Most of the code is in two shared packages, pinned by tag in
`requirements.txt` and `pyproject.toml`:

- [`opencontext-core`](https://github.com/codeforanchorage/opencontext-core):
  the MCP protocol, the HTTP handler and the AWS Lambda adapter.
- [`opencontext-arcgis-hub`](https://github.com/codeforanchorage/opencontext-arcgis-hub):
  everything this server shares with other ArcGIS servers, including
  discovery, queries and the polygon analytics.

What lives here is the Anchorage part: `plugins/anchorage_gis/` (the two
parcel tools, the municipal extent, MOA wording), `config.yaml` (server
settings and the instructions sent to the model), and `terraform/aws/`
(Lambda, API Gateway, WAF and alarms).

Production is one AWS Lambda behind API Gateway. `scripts/deploy.sh -e prod`
packages and deploys it; `scripts/smoke_prod.py` checks the live server
afterwards. See [docs/RUNBOOK.md](docs/RUNBOOK.md) for operations and
[CLAUDE.md](CLAUDE.md) for the development notes;
[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md),
[docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) and
[docs/TESTING.md](docs/TESTING.md) cover the rest.

---

## License

MIT. See [LICENSE](LICENSE).
