# Architecture

## Overview

This repo is a fork of OpenContext, a plugin-based MCP framework. Each
deployment runs **one** server with **one** plugin. Here that plugin is
`anchorage_gis`.

## One Fork = One Server

**Enforcement:**
- `scripts/deploy.sh` validates config before deployment
- `plugin_manager.py` fails if multiple plugins are enabled

**Multiple servers:** Fork again per plugin, deploy each separately.

## Components

Two parts are installed packages, pinned to a tag in `requirements.txt`
and `pyproject.toml`, and are not directories in this repo:

```
opencontext-core            (package: github.com/codeforanchorage/opencontext-core)
├── core/
│   ├── interfaces.py       # MCPPlugin, DataPlugin, ToolDefinition
│   ├── plugin_manager.py   # Discovery, loading, routing
│   ├── mcp_server.py       # MCP JSON-RPC handler
│   └── validators.py       # Config validation
└── server/
    ├── adapters/aws_lambda.py   # Lambda handler entry point
    └── http_handler.py          # HTTP request handling

opencontext-arcgis-hub      (package: github.com/codeforanchorage/opencontext-arcgis-hub)
└── arcgis_hub/             # ArcGISHubPlugin: the 14 shared tools, tenant
                            #   allowlist, WHERE validator, polygon analytics
```

In this repo:

```
plugins/
└── anchorage_gis/      # THE plugin this fork deploys: a subclass of
    ├── plugin.py       #   ArcGISHubPlugin with the Anchorage specifics
    └── config_schema.py

custom_plugins/         # User plugins (auto-discovered)
├── template/
│   └── plugin_template.py

terraform/aws/          # Lambda, API Gateway, custom domain, WAF, alarms
scripts/                # deploy.sh, local_server.py, smoke_*.py

client/                 # Go stdio-to-HTTP client (optional)
tests/                  # Unit tests
```

### Request Flow

```
Claude (claude.ai connector over HTTP, or Desktop / Code over stdio)
    → HTTP POST /mcp directly, or via stdio_bridge.py / the Go client
Lambda / Local Server
    → server.adapters.aws_lambda or scripts/local_server.py
    → MCP Server (core/mcp_server.py)
    → Plugin Manager
    → Plugin (anchorage_gis)
    → ArcGIS Online portal / ArcGIS Server REST APIs
```

## Plugins

Each deployment enables **exactly one** plugin.

### This deployment: Anchorage GIS

`plugins/anchorage_gis/` targets one ArcGIS Online organization (the
Municipality of Anchorage, `muniorg`) and exposes 16 read-only tools.
Fourteen come from the shared package: catalog discovery
(`find_gis_content`, `browse_gallery`, `search_spatial_layers`,
`search_layers_by_field`), schema (`get_item_details`,
`get_layer_schema`, `get_distinct_values`), queries (`query_data`,
`spatial_query_point`, `spatial_query_polygon`) and aggregation
(`aggregate_by_polygon`, `coverage_by_polygon`, `filter_by_polygon`,
`find_features_spanning_classifications`). Two are Anchorage-only:
`find_parcel` and `footprint_for_parcel`. Item ownership must match the
configured `org_id`, and service URLs must belong to the organization's
own tenant or an allowlisted host. See [SECURITY.md](SECURITY.md) for
the model and `CLAUDE.md` for the development notes.

The generic `ckan`, `arcgis` and `socrata` plugins of upstream OpenContext
are not in this repo; they remain in
[CityOfBoston/OpenContext](https://github.com/CityOfBoston/OpenContext).

### Custom Plugins

Plugins placed in `custom_plugins/` are auto-discovered. See
[CUSTOM_PLUGINS.md](CUSTOM_PLUGINS.md). A deployment runs one plugin, so
enabling another means disabling `anchorage_gis`.

## Plugin Interface

```python
class MCPPlugin(ABC):
    plugin_name: str
    plugin_type: PluginType
    plugin_version: str

    async def initialize() -> bool
    async def shutdown() -> None
    def get_tools() -> List[ToolDefinition]
    async def execute_tool(tool_name, arguments) -> ToolResult
    async def health_check() -> bool
```

## Endpoints

| Endpoint | Auth | Use |
|----------|------|-----|
| API Gateway `/mcp` (custom domain `anchorage-gis.codeforanchorage.org`) | none; stage throttle + fleet WAF | Production |
| API Gateway `/mcp-gcc` | API key | M365 GCC Copilot connector |
| Local `scripts/local_server.py` | none | Development; same handler as Lambda |

No Lambda Function URL is created.

## Configuration

Single `config.yaml`, packaged inside the Lambda zip and read from
`$LAMBDA_TASK_ROOT` (not the `OPENCONTEXT_CONFIG` env var, which is kept
empty because of Lambda's 4 KB env-var cap). Validated at deploy and
runtime. See [DEPLOYMENT.md](DEPLOYMENT.md).

## Limits

The live values are in `terraform/aws/prod.tfvars` and `config.yaml`;
[RUNBOOK.md](RUNBOOK.md) says how to change them.

- **API Gateway:** stage throttle and a 29-second integration timeout
- **Lambda:** reserved concurrency; 28-second timeout
- **WAF:** fleet web ACL with a per-IP rate limit for this host
- **Stateless:** no shared state between requests
- **Logging:** CloudWatch, structured JSON, request IDs
