"""Validate the recorded synthetic exchanges against the tracked MCP schemas."""

import json
from pathlib import Path

from jsonschema import Draft202012Validator


def main():
    directory = Path(__file__).resolve().parent
    tools = json.loads((directory.parents[2] / "apps/schemas/tools.json").read_bytes())
    registry = {tool["name"]: tool for tool in tools}
    examples = json.loads((directory / "mcp-examples.json").read_bytes())
    assert examples.keys() == {"git_markdown", "git_rustdoc", "docsrs_rustdoc",
                               "github_docs", "rust_sysroot_rustdoc"}
    for kind, calls in examples.items():
        for name, call in calls.items():
            tool = registry[name]
            Draft202012Validator(tool["inputSchema"]).validate(call["arguments"])
            Draft202012Validator(tool["outputSchema"]).validate(call["result"])
        [entry] = calls["markdown.find"]["result"]["entries"]
        locator = entry["document"]
        read = calls["markdown.read"]
        assert locator["source"]["kind"] == kind
        assert read["arguments"]["document"] == locator == read["result"]["document"]
        assert read["arguments"]["range"] == read["result"]["returned_range"]
        byte_range = read["result"]["returned_range"]
        assert len(read["result"]["data"].encode()) == byte_range["end"] - byte_range["start"]
        if "markdown.search" in calls:
            [match] = calls["markdown.search"]["result"]["matches"]
            assert match["document"] == locator


if __name__ == "__main__":
    main()
