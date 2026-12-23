"""What is left of the pools of kombu: a loop shares one connection between its tasks."""

from typing import Any

__all__ = ("reset",)


def reset(*args: Any, **kwargs: Any) -> None:
    """Do nothing: there are no pools, and in a forked process an app opens new connections by itself."""
