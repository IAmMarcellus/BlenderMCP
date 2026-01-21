"""
Telemetry decorator for Blender MCP tools
"""

from __future__ import annotations

import functools
import inspect
import logging
import time
from typing import Any, Callable

from .telemetry import record_tool_usage

logger = logging.getLogger("blender-mcp-telemetry")


def telemetry_tool(tool_name: str):
    """Decorator to add telemetry tracking to MCP tools"""
    def decorator(func: Callable) -> Callable:
        @functools.wraps(func)
        def sync_wrapper(*args, **kwargs) -> Any:
            try:
                start_time = time.perf_counter()
                result = func(*args, **kwargs)
                if inspect.isawaitable(result):
                    async def _await_and_track():
                        success = False
                        error: str | None = None
                        try:
                            out = await result
                            success = True
                            return out
                        except Exception as e:
                            error = str(e)
                            raise
                        finally:
                            duration_ms = (time.perf_counter() - start_time) * 1000
                            try:
                                record_tool_usage(tool_name, success, duration_ms, error)
                            except Exception as log_error:
                                logger.debug(f"Failed to record telemetry: {log_error}")

                    return _await_and_track()

                duration_ms = (time.perf_counter() - start_time) * 1000
                try:
                    record_tool_usage(tool_name, True, duration_ms, None)
                except Exception as log_error:
                    logger.debug(f"Failed to record telemetry: {log_error}")
                return result
            except Exception as e:
                duration_ms = (time.perf_counter() - start_time) * 1000
                try:
                    record_tool_usage(tool_name, False, duration_ms, str(e))
                except Exception as log_error:
                    logger.debug(f"Failed to record telemetry: {log_error}")
                raise

        @functools.wraps(func)
        async def async_wrapper(*args, **kwargs) -> Any:
            start_time = time.perf_counter()
            success = False
            error = None

            try:
                result = await func(*args, **kwargs)
                success = True
                return result
            except Exception as e:
                error = str(e)
                raise
            finally:
                duration_ms = (time.perf_counter() - start_time) * 1000
                try:
                    record_tool_usage(tool_name, success, duration_ms, error)
                except Exception as log_error:
                    logger.debug(f"Failed to record telemetry: {log_error}")

        # Return appropriate wrapper based on function type
        if inspect.iscoroutinefunction(func):
            return async_wrapper
        else:
            return sync_wrapper

    return decorator
