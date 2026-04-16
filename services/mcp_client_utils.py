"""
MCP Client Utility for AIService.
Handles connection to one or more MCP servers and tool execution loop.
Includes parallel execution and production audit logging.
"""

import os
import asyncio
import logging
import json
from contextlib import AsyncExitStack
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from config import Config

logger = logging.getLogger("mcp_client")


class MCPClient:
    def __init__(self, server_params_list=None):
        """
        Initializes client with one or more MCP servers.
        server_params_list: List of StdioServerParameters objects.
        """
        if server_params_list is None:
            # Load registered servers from Config
            self.server_params_list = []
            for srv in Config.MCP_SERVERS:
                self.server_params_list.append(
                    StdioServerParameters(
                        command=srv["command"],
                        args=[srv["path"]],
                        env={**os.environ, "PYTHONPATH": Config.BASE_DIR},
                    )
                )
        else:
            self.server_params_list = server_params_list

    async def execute_with_tools(
        self, anthropic_client, model, system_prompt, messages, max_loops=5
    ):
        """
        Executes a conversation loop with Claude, handles parallel tool calls via multiple MCP servers.
        """
        async with AsyncExitStack() as stack:
            sessions = []
            for params in self.server_params_list:
                try:
                    read, write = await stack.enter_async_context(stdio_client(params))
                    session = await stack.enter_async_context(
                        ClientSession(read, write)
                    )
                    await session.initialize()
                    sessions.append(session)
                except Exception as e:
                    logger.error(
                        f"MCP: Failed to initialize session for server {params.command}: {e}"
                    )

            if not sessions:
                logger.error(
                    "MCP: No active sessions available. Falling back to non-tool response."
                )
                return anthropic_client.messages.create(
                    model=model,
                    max_tokens=1500,
                    system=system_prompt,
                    messages=messages,
                )

            # 1. Aggregate tools from all servers
            all_tools = []
            tool_to_session = {}  # Map tool name to its session

            for session in sessions:
                mcp_tools = await session.list_tools()
                for tool in mcp_tools.tools:
                    tool_to_session[tool.name] = session
                    all_tools.append(
                        {
                            "name": tool.name,
                            "description": tool.description,
                            "input_schema": tool.inputSchema,
                        }
                    )

            logger.info(
                f"MCP: Discovered {len(all_tools)} tools from {len(sessions)} servers."
            )

            current_messages = list(messages)

            for _ in range(max_loops):
                # 2. Call Claude
                response = anthropic_client.messages.create(
                    model=model,
                    max_tokens=1500,
                    system=system_prompt,
                    messages=current_messages,
                    tools=all_tools,
                )

                current_messages.append(
                    {"role": "assistant", "content": response.content}
                )

                # 3. Check for tool use
                tool_uses = [c for c in response.content if c.type == "tool_use"]
                if not tool_uses:
                    return response  # Final answer

                # 4. Execute tools IN PARALLEL
                tasks = []
                for tool_use in tool_uses:
                    session = tool_to_session.get(tool_use.name)
                    if session:
                        tasks.append(self._call_tool(session, tool_use))
                    else:
                        logger.error(
                            f"MCP: No session found for tool '{tool_use.name}'"
                        )

                if tasks:
                    tool_results = await asyncio.gather(*tasks)
                    current_messages.append({"role": "user", "content": tool_results})
                else:
                    break

            logger.warning("MCP: Maximum tool loops reached.")
            return response

    async def _call_tool(self, session, tool_use):
        """Helper to invoke a tool."""
        result_content = ""
        try:
            logger.info(f"MCP: Calling '{tool_use.name}' with {tool_use.input}")
            result = await session.call_tool(tool_use.name, tool_use.input)
            result_content = str(result.content)
            return {
                "type": "tool_result",
                "tool_use_id": tool_use.id,
                "content": result_content,
            }
        except Exception as e:
            logger.error(f"MCP: Tool '{tool_use.name}' failed: {e}")
            result_content = f"Error: {str(e)}"
            return {
                "type": "tool_result",
                "tool_use_id": tool_use.id,
                "content": result_content,
                "is_error": True,
            }


def run_mcp_loop_sync(anthropic_client, model, system_prompt, messages):
    """Sync wrapper to run the async MCP loop."""
    client = MCPClient()
    try:
        try:
            loop = asyncio.get_event_loop()
        except RuntimeError:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)

        if loop.is_running():
            import nest_asyncio

            nest_asyncio.apply()
            return loop.run_until_complete(
                client.execute_with_tools(
                    anthropic_client, model, system_prompt, messages
                )
            )
        else:
            return loop.run_until_complete(
                client.execute_with_tools(
                    anthropic_client, model, system_prompt, messages
                )
            )
    except Exception as e:
        logger.error(f"MCP Sync Wrapper error: {e}")
        raise
