# Originally from Kombu by Ask Solem & contributors (BSD-3-Clause)
# https://github.com/celery/kombu
"""Utilities."""

from .compat import fileno, maybe_fileno
from .functional import fxrange, maybe_list, reprcall, reprkwargs, retry_over_time
from .imports import symbol_by_name
from .objects import cached_property
from .uuid import uuid  # the function, and not its module

__all__ = (
    "cached_property",
    "fileno",
    "fxrange",
    "maybe_fileno",
    "maybe_list",
    "reprcall",
    "reprkwargs",
    "retry_over_time",
    "symbol_by_name",
    "uuid",
)
