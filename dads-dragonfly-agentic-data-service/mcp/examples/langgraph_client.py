# Copyright 2026 DragonflyDB, Ltd.
# SPDX-License-Identifier: Apache-2.0
"""Example: load dfly-mcp tools into a LangGraph ToolNode over stdio.

No LLM involved — this shows the plumbing an existing LangGraph agent needs
(MultiServerMCPClient -> list of tools -> ToolNode) by hand-crafting the
AIMessage tool_calls an LLM would normally produce.

Run from the repo root (after `uv sync --extra examples`):
    uv run python examples/langgraph_client.py
"""

import asyncio

from langchain_core.messages import AIMessage
from langchain_mcp_adapters.client import MultiServerMCPClient
from langgraph.graph import START, MessagesState, StateGraph
from langgraph.prebuilt import ToolNode

SERVER_CONFIG = {
    "dragonfly": {
        "command": "uv",
        "args": ["run", "dfly-mcp"],
        "transport": "stdio",
    }
}


def _tool_call(name: str, args: dict, call_id: str) -> AIMessage:
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": call_id}])


async def main() -> None:
    client = MultiServerMCPClient(SERVER_CONFIG)
    tools = await client.get_tools()
    print(f"Loaded {len(tools)} tools: {[t.name for t in tools]}\n")

    # ToolNode must run inside a compiled graph (it relies on LangGraph's
    # Runtime context), so wrap it in the smallest graph that will execute it.
    graph = StateGraph(MessagesState)
    graph.add_node("tools", ToolNode(tools))
    graph.add_edge(START, "tools")
    app = graph.compile()

    set_call = _tool_call(
        "string_set",
        {"key": "example:greeting", "value": "hello from langgraph"},
        "call_1",
    )
    result = await app.ainvoke({"messages": [set_call]})
    print("string_set ->", result["messages"][-1].content)

    get_call = _tool_call("string_get", {"key": "example:greeting"}, "call_2")
    result = await app.ainvoke({"messages": [get_call]})
    print("string_get ->", result["messages"][-1].content)


if __name__ == "__main__":
    asyncio.run(main())
