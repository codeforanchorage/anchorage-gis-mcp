# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Build & Development Commands

```bash
# Install dependencies (uv preferred, pip fallback)
uv sync --extra dev                  # or: pip install -r requirements-dev.txt
# Lambda runs python3.14 (Amazon Linux 2023; terraform/aws/main.tf runtime
# and deploy.sh --python-version must match). deploy.sh installs the
# versions in uv.lock and refuses a tree with uncommitted changes
# (--allow-dirty overrides), so commit before deploying. To take newer
# library versions: `uv lock --upgrade-package <name>` for runtime
# packages, run the tests, commit uv.lock, then deploy.

# Run local MCP server (no Lambda needed)
python3 scripts/local_server.py      # Serves on http://localhost:8000/mcp

# Validate config
python3 -c "from core.validators import load_and_validate_config; load_and_validate_config('config.yaml')"

# Tests
uv run pytest tests/ -n auto                                    # All tests, parallel
uv run pytest tests/test_anchorage_gis_plugin.py -v                      # Single file
uv run pytest tests/test_anchorage_gis_plugin.py::TestClass::test_name -v  # Single test
uv run pytest tests/ --cov=plugins --cov-report=term-missing  # With coverage (80% minimum)

# Linting (ruff)
uv run ruff check plugins/ tests/      # Check
uv run ruff check plugins/ tests/ --fix # Auto-fix
# Do NOT run `ruff format` across the repo. The source is hand-wrapped to
# ~79 cols and is not format-clean; a wholesale run produces a diff
# thousands of lines long that buries real changes. `ruff check` is the bar.

# Pre-commit hooks
pre-commit run --all-files

# Go client (requires Go 1.21+)
cd client && make build

# Deploy to AWS
./scripts/deploy.sh --environment prod   # prod is the only environment
```

## Architecture

**Core rule: One Fork = One MCP Server.** Each deployment runs exactly ONE plugin. This is enforced at config validation time (`core/validators.py`) and at runtime (`PluginManager.load_plugins()`). To deploy multiple MCP servers, fork the repo per plugin.

**The MCP server core is a dependency, not code in this repo.** `core/` and `server/` come from the [`opencontext-core`](https://github.com/codeforanchorage/opencontext-core) package, pinned to a tag in `requirements.txt` and `pyproject.toml` (keep the two in step; `tests/test_core_dependency.py` checks). To change protocol or transport behaviour, change it there, tag a release, and move the pin here. Do not re-create `core/` or `server/` in this repo: a local copy shadows the package. `scripts/deploy.sh` installs the package next to `plugins/` in the Lambda zip, so the handler string is unchanged. To work on both at once: `pip install -e ../../opencontext-core`. Run commands from the repo root, which is where the installed core looks for `plugins/`.

**The GIS plugin's shared code is a dependency too.** `plugins/anchorage_gis/plugin.py` is a small subclass of `arcgis_hub.plugin.ArcGISHubPlugin` from the [`opencontext-arcgis-hub`](https://github.com/codeforanchorage/opencontext-arcgis-hub) package, pinned to a tag in `requirements.txt` and `pyproject.toml` (`tests/test_hub_dependency.py` checks they agree and match what is installed). The package holds everything this server has in common with the other ArcGIS Hub servers: discovery, schema, attribute and spatial queries, the polygon analytics, the tenant allowlist, the per-call budget / retry / metadata cache, and structured output, together with the tests for all of that. This repo keeps only what is specific to Anchorage: MOA wording (`TEXT`), the municipal bounding box, the assessor-layer banner, the two parcel tools (`find_parcel`, `footprint_for_parcel`), the address lookup (`find_address`, with its parser in `plugins/anchorage_gis/addresses.py`), and the intersection lookup (`find_intersection`, in `plugins/anchorage_gis/intersections.py`). To change shared behaviour, change it in opencontext-arcgis-hub, tag a release, and move the pin here; a fix made there reaches every GIS server that moves its pin, instead of being ported by hand. To work on both at once: `pip install -e ../opencontext-arcgis-hub` (adjust the path). Do not create an `arcgis_hub/` directory in this repo: a local copy shadows the package.

**Request flow:**
```
Claude (stdio) → Go client (client/) or stdio_bridge.py → HTTP POST /mcp
  → Lambda (server/adapters/aws_lambda.py) or scripts/local_server.py
  → both call UniversalHTTPHandler (server/http_handler.py), so local
    dev enforces the same Origin allowlist and MCP-Protocol-Version
    checks as prod
  → server/http_handler.py → core/mcp_server.py (JSON-RPC 2.0)
  → core/plugin_manager.py → Plugin → External API
```

**Key modules:**
- `core/interfaces.py` — Abstract bases: `MCPPlugin`, `DataPlugin`, plus `ToolDefinition`, `ToolResult`, `PluginType` enum
- `core/plugin_manager.py` — Discovers plugins by scanning `plugins/` and `custom_plugins/` for `plugin.py` files. Registers tools with `pluginname__toolname` prefix. Routes `tools/call` to the correct plugin.
- `core/mcp_server.py` — Handles MCP JSON-RPC methods. Dual-era: legacy revisions (≤2025-11-25) get `initialize`, `tools/list`, `tools/call`, `ping` on a session; the modern revision (2026-07-28) is stateless — every request carries `_meta` (protocol version, client info/capabilities), `server/discover` replaces `initialize`, results carry `resultType` and cache hints, and the Streamable HTTP headers (`Mcp-Method`, `Mcp-Name`, `MCP-Protocol-Version`) must mirror the body or the request is a 400/-32020
- `core/validators.py` — Loads and validates config; enforces the single-plugin rule. On Lambda the file comes from the deployment package, not the env var — see Configuration below.
- `server/adapters/aws_lambda.py` — AWS Lambda entry point (handler: `server.adapters.aws_lambda.lambda_handler`). The only one; a second, unreferenced `server/lambda_handler.py` was removed.
- `server/http_handler.py` — Cloud-agnostic HTTP handler shared by Lambda and local server
- `stdio_bridge.py` — Python stdio-to-HTTP bridge for connecting Claude Desktop/Code to the local server (alternative to Go client)

**Plugins** (`plugins/`): `anchorage_gis`. This fork keeps only what it runs or imports; the generic `ckan`, `arcgis` and `socrata` plugins of upstream OpenContext that it did not use were deleted (they remain in [CityOfBoston/OpenContext](https://github.com/CityOfBoston/OpenContext)). A plugin implements `MCPPlugin` (or `DataPlugin` with `search_datasets`, `get_dataset`, `query_data`). Custom plugins go in `custom_plugins/` and are auto-discovered.

## Plugin Development

New plugins must implement `MCPPlugin` (or `DataPlugin` for data sources). Place in `custom_plugins/<name>/plugin.py`. The class must define `plugin_name`, `plugin_type`, `plugin_version` and implement `initialize()`, `shutdown()`, `get_tools()`, `execute_tool()`, `health_check()`. Tool names are auto-prefixed — return bare names from `get_tools()`.

## Configuration

Copy `config-example.yaml` to `config.yaml`. Enable exactly one plugin. Config does **NOT** support `${ENV_VAR}` substitution: `core/validators.py::load_and_validate_config` is a plain `yaml.safe_load`, so a `${VAR}` reaches the plugin as that literal string. Read secrets from `os.environ` in the plugin's `initialize()` instead, and never put one in `config.yaml` -- it is deployed with the Lambda.

**The core is deployment-neutral** — it is shared by every OpenContext server, so nothing specific to Anchorage GIS belongs in it; per-deployment behaviour comes from `config.yaml`:

- `server_mcp_paths` — the request paths the handler serves (default `["/mcp"]`). This deployment lists `/mcp/` (API Gateway routes the trailing slash to the Lambda, and the handler 404s a path it does not list) and `/mcp-gcc` too; dropping `/mcp-gcc` 404s the GCC Copilot connector, and `tests/test_deployment_config.py` pins it to `enable_gcc_route` in `prod.tfvars`.
- `server_allowed_origins` — the complete browser-origin allowlist (replaces the defaults in `core/validators.py`; first entry is the default CORS origin). Unset here, so the defaults apply.
- `instructions` — wins over the plugin's own `MCPPlugin.get_instructions()`, which is the fallback when config sets none.

Plugins are found under `core.plugin_manager.plugin_root()`: `$OPENCONTEXT_PLUGIN_ROOT`, else the directory `core/` sits in when `plugins/` is there too (the Lambda zip), else `$LAMBDA_TASK_ROOT` / the current directory (local development, where core is in site-packages).

**On Lambda, `config.yaml` ships INSIDE the deployment zip** — `scripts/deploy.sh` copies it into the package and `http_handler.py` reads it from `$LAMBDA_TASK_ROOT` at runtime. Terraform deliberately sets `OPENCONTEXT_CONFIG = ""`. The env var is still honoured when non-empty, but it must stay empty: AWS caps total Lambda env-var size at 4KB, and serialising the config there broke `terraform apply` once the `instructions` block grew past ~3KB. Do not move config back into it, and keep other env vars small.

Two AWS sizing values are read from `config.yaml` in preference to `terraform/aws/prod.tfvars` — `lambda_memory` and `lambda_timeout` (see the `locals` block in `terraform/aws/main.tf`). Editing them in the tfvars alone silently does nothing. `lambda_name` uses the opposite precedence, so check `main.tf` per variable rather than assuming.

**`terraform/aws/config.yaml` is a BUILD ARTIFACT, not a source file.** `scripts/deploy.sh` (line 307) copies the repo-root `config.yaml` over it during packaging, and it is gitignored. Two consequences: edits made directly to it vanish on the next deploy, and a bare `terraform plan` run inside `terraform/aws/` (without the packaging steps) reads the STALE copy — so a config change shows up as nothing but a code-hash diff, and a "timeout fix" can appear to apply while changing nothing. Always go through `./scripts/deploy.sh -e prod`, which repackages before planning.

**Timeout ladder** — each layer must sit under the one above it:

| Layer | Value | Why |
|---|---|---|
| API Gateway integration | 29s | hard REST limit, not adjustable |
| Lambda (`lambda_timeout`) | 28s | self-terminates before the gateway gives up |
| Per-call budget (`TOOL_CALL_BUDGET_S`, anchorage_gis) | 24s | shared by every upstream request in one tool call; per-request timeouts shrink to what is left, and 5xx/connection retries stop when <4s remains |
| Plugin HTTP (`plugins.*.timeout`) | 20s | a hung upstream returns a readable tool error instead of the Lambda being killed mid-flight |

## CI

There is none: the GitHub Actions workflows were removed in `797db13` (this fork is for sharing, not CI). The local gates before a deploy are `ruff check .`, `pytest`, `pip-audit -r requirements.txt`, and after deploying `python scripts/smoke_prod.py` (40 checks, both protocol eras).
