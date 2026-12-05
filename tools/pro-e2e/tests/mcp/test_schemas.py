"""What the server's tool list tells an agent about each tool's input."""

import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from pro_e2e.mcp.server import mcp, without_titles

pytestmark = pytest.mark.integration

# MCP's default limits, below the CLI's: an agent's context is scarce.
MCP_DEFAULT_LIMIT = 20


@pytest.mark.parametrize(
    "schema, expected",
    [
        pytest.param(
            {"title": "Limit", "type": "integer", "default": 20},
            {"type": "integer", "default": 20},
            id="an-annotation",
        ),
        pytest.param(
            {
                "properties": {
                    "title": {"title": "Title", "type": "string"},
                },
            },
            {"properties": {"title": {"type": "string"}}},
            id="a-parameter-named-title",
        ),
        pytest.param(
            {
                "$defs": {
                    "GroupBy": {"title": "GroupBy", "enum": ["unit"]},
                },
                "anyOf": [{"title": "A", "type": "string"}],
            },
            {
                "$defs": {"GroupBy": {"enum": ["unit"]}},
                "anyOf": [{"type": "string"}],
            },
            id="nested-schemas",
        ),
    ],
)
def test_without_titles_drops_only_title_annotations(schema, expected):
    assert without_titles(schema) == expected


def titles_in(schema):
    """Every title annotation anywhere in ``schema``."""
    if isinstance(schema, list):
        return [title for item in schema for title in titles_in(item)]
    if not isinstance(schema, dict):
        return []
    found = [schema["title"]] if "title" in schema else []
    for key, value in schema.items():
        if key in ("properties", "$defs"):
            found += [t for sub in value.values() for t in titles_in(sub)]
        elif key != "title":
            found += titles_in(value)
    return found


@pytest.mark.asyncio
async def test_listed_tools_have_no_title_annotations():
    async with create_connected_server_and_client_session(mcp) as client:
        listed = await client.list_tools()

    assert {
        tool.name: titles_in(tool.inputSchema)
        for tool in listed.tools
        if titles_in(tool.inputSchema)
    } == {}


@pytest.mark.asyncio
async def test_listing_limits_default_lower_than_the_cli_s():
    async with create_connected_server_and_client_session(mcp) as client:
        listed = await client.list_tools()

    schemas = {tool.name: tool.inputSchema for tool in listed.tools}
    assert {
        (name, parameter): schemas[name]["properties"][parameter]["default"]
        for name, parameter in (
            ("campaign_status", "problems_limit"),
            ("unit_history", "limit"),
            ("find_scenarios", "limit"),
        )
    } == {
        ("campaign_status", "problems_limit"): MCP_DEFAULT_LIMIT,
        ("unit_history", "limit"): MCP_DEFAULT_LIMIT,
        ("find_scenarios", "limit"): MCP_DEFAULT_LIMIT,
    }
