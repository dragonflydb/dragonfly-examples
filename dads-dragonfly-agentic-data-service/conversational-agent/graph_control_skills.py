# Copyright 2026 DragonflyDB, Ltd.
# SPDX-License-Identifier: Apache-2.0
"""
Graph Control Skills Module
===========================
Encapsulates advanced LangGraph Pregel flow-control operations:
1. Time Travel & Checkpoint Rollbacks
2. Human-in-the-Loop Interrupts & Execution Resumption
3. Dynamic State Injection & Strategic Node Steering
"""

import logging
from typing import Any, Dict, List, Optional
from langchain_core.messages import BaseMessage, HumanMessage
from langgraph.errors import NodeInterrupt
from langgraph.pregel.types import StateSnapshot

logger = logging.getLogger(__name__)


class GraphControlSkills:
    """Helper wrapper for dynamic flow control on a compiled LangGraph instance."""

    def __init__(self, compiled_graph: Any):
        """
        :param compiled_graph: The compiled LangGraph Pregel instance.
        """
        self.graph = compiled_graph

    # --------------------------------------------------------------------------
    # 1. TIME TRAVEL & ROLLBACK SKILLS
    # --------------------------------------------------------------------------

    async def get_history(self, config: Dict[str, Any], limit: int = 10) -> List[StateSnapshot]:
        """Fetch past state snapshots for a specific thread."""
        snapshots = []
        async for snapshot in self.graph.aget_state_history(config):
            snapshots.append(snapshot)
            if len(snapshots) >= limit:
                break
        return snapshots

    async def rollback_n_steps(self, config: Dict[str, Any], steps_back: int = 1) -> Optional[Dict[str, Any]]:
        """
        Roll back the session thread state by N steps in history.

        :param config: The RunnableConfig containing thread_id.
        :param steps_back: Number of turns/checkpoints to revert.
        :return: Updated state dict or None if history is too shallow.
        """
        history = await self.get_history(config, limit=steps_back + 1)
        if len(history) <= steps_back:
            logger.warning("History is too shallow to perform rollback of %s steps.", steps_back)
            return None

        target_snapshot = history[steps_back]
        
        # Revert state to target checkpoint
        await self.graph.aupdate_state(
            target_snapshot.config,
            values=None,  # Passing None restores exact values at checkpoint
        )
        logger.info("Thread %s rolled back %d step(s).", config.get("configurable", {}).get("thread_id"), steps_back)
        return await self.graph.aget_state(config)

    # --------------------------------------------------------------------------
    # 2. HUMAN-IN-THE-LOOP (HITL) SKILLS
    # --------------------------------------------------------------------------

    @staticmethod
    def trigger_approval_gate(action_name: str, payload: Dict[str, Any], description: str = "") -> None:
        """
        Raises a NodeInterrupt to freeze graph execution until a human approves.

        :param action_name: Name of the restricted tool or action.
        :param payload: Parameters intended for the restricted action.
        :param description: Human-readable note on why approval is requested.
        """
        interrupt_data = {
            "action": action_name,
            "payload": payload,
            "description": description or f"Approval required for '{action_name}'",
        }
        logger.info("Triggering HITL Approval Gate for: %s", action_name)
        raise NodeInterrupt(interrupt_data)

    async def resume_execution(self, config: Dict[str, Any], resume_input: Optional[Any] = None) -> Dict[str, Any]:
        """
        Resumes execution of a paused/interrupted graph thread.

        :param config: The RunnableConfig containing thread_id.
        :param resume_input: Optional approval payload or updated user decision.
        """
        logger.info("Resuming execution for thread: %s", config.get("configurable", {}).get("thread_id"))
        return await self.graph.ainvoke(resume_input, config=config)

    # --------------------------------------------------------------------------
    # 3. NODE STEERING & DYNAMIC INJECTION SKILLS
    # --------------------------------------------------------------------------

    async def reset_session_clean(self, config: Dict[str, Any]) -> None:
        """
        Wipes message history completely for the given session config, starting fresh.
        """
        await self.graph.aupdate_state(
            config,
            {"messages": []},
            as_node="__start__"
        )
        logger.info("Session history wiped clean for thread: %s", config.get("configurable", {}).get("thread_id"))

    async def inject_and_redirect(
        self,
        config: Dict[str, Any],
        state_updates: Dict[str, Any],
        target_node: str,
    ) -> None:
        """
        Injects data directly into state and forces the graph execution engine 
        to execute `target_node` next.

        :param config: RunnableConfig for the thread.
        :param state_updates: Key-value dictionary of state variables to update.
        :param target_node: Name of the node to jump to.
        """
        await self.graph.aupdate_state(
            config,
            values=state_updates,
            as_node=target_node,
        )
        logger.info("Injected state updates and redirected graph to node: '%s'", target_node)