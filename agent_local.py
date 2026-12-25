#!/usr/bin/env python3
"""Local Ollama agent with bounded memory and privacy-aware caching."""

import json
import os
from typing import Any, List

from dotenv import load_dotenv
from flight_analysis import analyze_flight_operations
from monitoring import record_cache_event, record_stealth_request, set_cache_entries
from performance import (
    PerformanceTunedAgent,
    PrivacyAwareResponseCache,
    get_validated_env_int,
)

load_dotenv()

try:
    from langchain_classic.agents import AgentType, initialize_agent
    from langchain_classic.chains import LLMMathChain
    from langchain_classic.memory import ConversationBufferWindowMemory
    from langchain_core.tools import Tool
    from langchain_ollama import OllamaLLM
except ImportError as exc:
    raise ImportError(
        "Missing local-agent dependencies. Install requirements_local.txt."
    ) from exc

DEFAULT_MEMORY_WINDOW_TURNS = 6


def _build_tools(llm: Any) -> List[Any]:
    """Build the reusable tools for the local Ollama agent."""

    def run_flight_analysis(payload: str) -> str:
        """Analyze flight and event intelligence data from a JSON payload."""
        error_message = (
            "Invalid FlightIntel payload. Expected a JSON object with: "
            "flights (list), optional events (list), optional filters (object), "
            "optional search_query (string), and optional search_limit (integer)."
        )
        try:
            parsed = json.loads(payload)
        except json.JSONDecodeError:
            return error_message

        if not isinstance(parsed, dict):
            return error_message

        try:
            search_limit = int(parsed.get("search_limit") or 10)
        except (TypeError, ValueError):
            return error_message

        result = analyze_flight_operations(
            flights=parsed.get("flights") or [],
            events=parsed.get("events") or [],
            filters=parsed.get("filters") or {},
            search_query=parsed.get("search_query"),
            search_limit=search_limit,
        )
        return json.dumps(result, indent=2, sort_keys=True)

    math_chain = LLMMathChain.from_llm(llm=llm)
    return [
        Tool(
            name="FlightIntel",
            func=run_flight_analysis,
            description=(
                "Analyze flight and event datasets for filtering, search, threat signals, "
                "and stealth overlays. Input must be JSON with flights and optional events, "
                "filters, and search_query."
            ),
        ),
        Tool(
            name="Calculator",
            func=math_chain.run,
            description="Perform multi-step mathematical calculations.",
        ),
    ]


def _build_agent_executor(memory_enabled: bool) -> Any:
    """Construct a local agent executor with optional bounded memory."""
    llm = OllamaLLM(
        model=os.getenv("OLLAMA_MODEL", "qwen2:7b"),
        temperature=0.2,
        base_url=os.getenv("OLLAMA_BASE_URL", "http://localhost:11434"),
    )
    memory = None
    if memory_enabled:
        memory = ConversationBufferWindowMemory(
            k=get_validated_env_int(
                "AGENT_MEMORY_WINDOW", DEFAULT_MEMORY_WINDOW_TURNS, minimum=1
            ),
            memory_key="chat_history",
            return_messages=True,
        )

    return initialize_agent(
        _build_tools(llm),
        llm,
        agent=AgentType.ZERO_SHOT_REACT_DESCRIPTION,
        memory=memory,
        verbose=False,
        handle_parsing_errors=True,
    )


def create_agent() -> Any:
    """Create the local agent and a stateless stealth counterpart."""
    response_cache = PrivacyAwareResponseCache(
        max_entries=get_validated_env_int("AGENT_CACHE_MAX_ENTRIES", 128),
        ttl_seconds=get_validated_env_int("AGENT_CACHE_TTL_SECONDS", 300),
        on_event=record_cache_event,
        on_size_change=set_cache_entries,
    )
    return PerformanceTunedAgent(
        primary_agent=_build_agent_executor(memory_enabled=True),
        stealth_agent_factory=lambda: _build_agent_executor(memory_enabled=False),
        response_cache=response_cache,
        on_cache_event=record_cache_event,
        on_stealth_request=record_stealth_request,
    )
