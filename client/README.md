# OpenContext Client

Stdio client for connecting Claude Desktop to an OpenContext MCP server,
such as this one at `https://anchorage-gis.codeforanchorage.org/mcp`.
Most people do not need it: Claude connects to that URL directly as a
custom connector (see the main [README](../README.md)). This repo does
not publish binaries; build the client from source.

## Installation

### Build from Source

Requirements: Go 1.21+

**Build for your platform:**

```bash
cd client
make build
```

**Build for all platforms (cross-compilation):**

```bash
cd client
make build-all
```

This produces binaries for macOS (Intel/ARM), Linux (amd64/arm64), and Windows (amd64).

## Usage

### Connecting to Claude

**Recommended: Claude Connectors** (same on Claude.ai and Claude Desktop)

1. Go to **Settings** → **Connectors** (or **Customize** → **Connectors** on claude.ai)
2. Click **Add custom connector**
3. Enter a name and the server URL (`https://anchorage-gis.codeforanchorage.org/mcp`)

**Alternative: Go client with Claude Desktop config**

If you prefer the config file approach, add to `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "my-mcp-server": {
      "command": "/path/to/opencontext-client",
      "args": ["https://anchorage-gis.codeforanchorage.org"]
    }
  }
}
```

The client automatically appends `/mcp` to the URL.

### Command Line

```bash
# Using the server URL as argument
./opencontext-client https://anchorage-gis.codeforanchorage.org

# Using environment variable
export OPENCONTEXT_LAMBDA_URL=https://anchorage-gis.codeforanchorage.org
./opencontext-client
```

## Environment Variables

- `OPENCONTEXT_LAMBDA_URL`: the server's base URL (required if not provided as argument)
- `OPENCONTEXT_TIMEOUT`: HTTP request timeout in seconds (default: 30)

## How It Works

The client reads MCP JSON-RPC messages from stdin and forwards them to the server's `/mcp` endpoint via HTTP POST. Responses are written to stdout in the same JSON-RPC format.

This allows Claude Desktop to communicate with OpenContext MCP servers running on AWS Lambda using the stdio transport protocol, bridging it to HTTP.

**Note:** The recommended way to connect is via [Claude Connectors](https://claude.ai/customize/connectors) (works on both Claude.ai and Claude Desktop). The Go client is an alternative for the config file approach.
