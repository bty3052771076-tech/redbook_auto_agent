"""Autonomous editorial task orchestration."""

__all__ = [
    "AgentJob",
    "AgentRunResult",
    "EditorialAgentConfig",
    "EditorialAgentTools",
    "run_editorial_agent",
]


def __getattr__(name):
    # Single-action workers use capabilities without building the legacy graph.
    if name in __all__:
        from . import editorial_agent
        return getattr(editorial_agent, name)
    raise AttributeError(name)
