"""Checks that THIS deployment's config agrees with its infrastructure.

Unlike the rest of the suite these are about the Anchorage GIS
deployment, not the shared core: they read the real config.yaml and
terraform/aws/prod.tfvars and fail when the two drift apart.
"""

import re
from pathlib import Path

import pytest

from core.validators import get_http_settings, load_and_validate_config

REPO_ROOT = Path(__file__).resolve().parent.parent
PROD_TFVARS = REPO_ROOT / "terraform" / "aws" / "prod.tfvars"
CONFIG_FILES = ("config.yaml",)
GCC_PATH = "/mcp-gcc"


def _gcc_route_enabled() -> bool:
    match = re.search(
        r"^\s*enable_gcc_route\s*=\s*(true|false)\b",
        PROD_TFVARS.read_text(encoding="utf-8"),
        re.MULTILINE,
    )
    return bool(match) and match.group(1) == "true"


def _tfvar_int(name: str) -> int:
    """Read a bare integer variable out of prod.tfvars."""
    text = PROD_TFVARS.read_text(encoding="utf-8")
    match = re.search(rf"^{name}\s*=\s*(\d+)\s*$", text, re.MULTILINE)
    assert match, f"{name} not found in {PROD_TFVARS}"
    return int(match.group(1))


@pytest.mark.parametrize("config_name", CONFIG_FILES)
class TestInstructions:
    """Claude Code shows a client about the first 4,090 characters of
    a server's instructions. At 5,912 the last section -- the address
    guidance, the most-used part -- never arrived."""

    def test_they_fit_what_clients_show(self, config_name):
        config = load_and_validate_config(str(REPO_ROOT / config_name))
        assert len(config["instructions"]) < 4000

    def test_address_guidance_comes_first(self, config_name):
        config = load_and_validate_config(str(REPO_ROOT / config_name))
        assert "find_address" in config["instructions"][:600]


@pytest.mark.parametrize("config_name", CONFIG_FILES)
class TestMcpRoutes:
    """The handler 404s any path the config does not list, so a route
    API Gateway forwards must also be in `server_mcp_paths`."""

    def test_public_route_is_served(self, config_name):
        config = load_and_validate_config(str(REPO_ROOT / config_name))
        assert "/mcp" in get_http_settings(config)["mcp_paths"]

    def test_trailing_slash_is_served(self, config_name):
        """API Gateway routes /mcp/ to the Lambda too; unlisted, the
        handler answers a hand-pasted URL with a 404."""
        config = load_and_validate_config(str(REPO_ROOT / config_name))
        assert "/mcp/" in get_http_settings(config)["mcp_paths"]

    def test_gcc_route_matches_terraform(self, config_name):
        """enable_gcc_route = true creates /mcp-gcc at the gateway; if
        the config does not list the path too, the Copilot connector gets
        a 404 from the Lambda behind a route that looks healthy."""
        config = load_and_validate_config(str(REPO_ROOT / config_name))
        served = GCC_PATH in get_http_settings(config)["mcp_paths"]
        assert served == _gcc_route_enabled()


API_GATEWAY_TF = REPO_ROOT / "terraform" / "aws" / "api_gateway.tf"


class TestCapacity:
    """Throttle and concurrency settings that only bite under real load.

    Ported from anchorage-ecode-mcp c6ca0e2.
    """

    def test_stage_throttle_reads_the_tfvars(self):
        """The stage-wide method settings must use the tfvars, not literals.

        They are the ONLY throttle on the unkeyed public /mcp route (the
        usage plan applies to API-key requests, i.e. /mcp-gcc). With
        literals here, raising api_*_limit in prod.tfvars would silently
        change nothing for real users.
        """
        text = API_GATEWAY_TF.read_text(encoding="utf-8")
        block = re.search(
            r'resource "aws_api_gateway_method_settings" "mcp_post" \{'
            r".*?\n\}",
            text,
            re.DOTALL,
        )
        assert block, "aws_api_gateway_method_settings.mcp_post not found"
        body = block.group(0)
        assert re.search(
            r"throttling_burst_limit\s*=\s*var\.api_burst_limit", body
        )
        assert re.search(
            r"throttling_rate_limit\s*=\s*var\.api_rate_limit", body
        )

    def test_burst_at_least_rate(self):
        assert _tfvar_int("api_burst_limit") >= _tfvar_int("api_rate_limit")

    def test_reserved_concurrency_covers_burst(self):
        """Every request the gateway admits in a burst should find a Lambda
        slot; otherwise the overflow surfaces as Lambda throttles (502s)
        rather than clean gateway 429s."""
        assert _tfvar_int("lambda_reserved_concurrency") >= _tfvar_int(
            "api_burst_limit"
        )


class TestConfigIsARegularFile:
    def test_config_yaml_is_not_stored_as_a_symlink(self):
        """git held config.yaml with mode 120000 (a symlink whose target
        was the YAML text), inherited from upstream. A Windows checkout
        with core.symlinks=false writes it as a file; a Linux or macOS
        clone would get a dangling link and no config."""
        import shutil
        import subprocess
        from pathlib import Path

        root = Path(__file__).resolve().parent.parent
        if not shutil.which("git") or not (root / ".git").exists():
            pytest.skip("not a git checkout")
        out = subprocess.run(
            ["git", "ls-files", "-s", "config.yaml"],
            cwd=root, capture_output=True, text=True, check=True,
        ).stdout
        assert out.startswith("100644 "), out
