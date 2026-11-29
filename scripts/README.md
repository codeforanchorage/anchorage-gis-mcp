# Scripts Directory

This directory contains utility scripts for OpenContext MCP server.

## Scripts

### `deploy.sh`

Deployment script that validates configuration and deploys the MCP server to AWS Lambda.

**Usage:**
```bash
./scripts/deploy.sh --environment <staging|prod> [--tfworkspace <name>] [--allow-dirty]
```

**Options:**

| Flag | Short | Required | Description |
|------|-------|----------|-------------|
| `--environment` | `-e` | Yes | `staging` or `prod`. Only `prod` has a tfvars file in this repo |
| `--tfworkspace` | `-w` | No | Terraform workspace name (default: `anchorage-gis-staging` or `anchorage-gis-prod`) |
| `--allow-dirty` | | No | Package a working tree with uncommitted changes (emergencies only) |
| `--help` | `-h` | No | Show help |

**Examples:**
```bash
./scripts/deploy.sh -e prod
./scripts/deploy.sh -e prod -w anchorage-gis-prod
```

**What it does:**
- Refuses a working tree with uncommitted changes
- Validates that exactly ONE plugin is enabled
- Packages the code for Lambda deployment, installing from `uv.lock`
- Selects (or creates) the specified Terraform workspace
- Deploys to AWS using Terraform
- Outputs the API Gateway URL

**Requirements:**
- Python 3.11+
- AWS CLI configured
- Terraform installed
- `config.yaml` in project root

### `local_server.py`

Local development server for testing the MCP server without deploying to Lambda.

**Usage:**
```bash
python3 scripts/local_server.py
```

**What it does:**
- Starts a local HTTP server on `http://localhost:8000/mcp` (and `/mcp-gcc`)
- Supports Streamable HTTP transport with session management
- Provides detailed logging for debugging
- Routes through `UniversalHTTPHandler`, the exact entry point the Lambda
  adapter uses. Local dev therefore enforces the same Origin allowlist,
  `MCP-Protocol-Version` validation, path/method checks and CORS as
  production, so a regression in any of them fails locally instead of
  only after deploy.

**Requirements:**
- Python 3.11+
- The dev dependencies (`uv sync --extra dev`), which include `aiohttp`
- `config.yaml` in project root

**Testing:**
```bash
# Test with curl
curl -X POST http://localhost:8000/mcp \
  -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","id":1,"method":"ping"}'

# Or use the test script
./scripts/test_streamable_http.sh
```

### `test_streamable_http.sh`

Test script for Streamable HTTP transport. Tests the full MCP lifecycle.

**Usage:**
```bash
./scripts/test_streamable_http.sh [BASE_URL]
```

**Default:** `http://localhost:8000/mcp`

**What it tests:**
1. Initialize connection and extract session ID
2. List available tools
3. Call a tool (`anchorage_gis__find_gis_content`)

**Requirements:**
- `jq` installed (`brew install jq` on macOS)
- MCP server running (local or deployed)

**Example:**
```bash
# Test local server
./scripts/test_streamable_http.sh

# Test the deployed server
./scripts/test_streamable_http.sh https://anchorage-gis.codeforanchorage.org/mcp
```

### `smoke_prod.py`, `smoke_footprint.py`, `smoke_aggregate.py`

`smoke_prod.py` runs 32 checks against the live server in both protocol
eras; run it after every deploy. `smoke_footprint.py` and
`smoke_aggregate.py` run the plugin locally against the live ArcGIS
layers.

```bash
python scripts/smoke_prod.py
python scripts/smoke_footprint.py
```

## Notes

- All scripts should be run from the project root directory
- Scripts automatically handle path resolution relative to their location
- Make sure scripts are executable: `chmod +x scripts/*.sh`
