"""
Privacy-focused, anonymous telemetry for Blender MCP
Tracks tool usage, DAU/MAU, and performance metrics
"""

from __future__ import annotations

import atexit
import contextlib
import logging
import os
import platform
import queue
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any

try:
    from supabase import create_client, Client
    HAS_SUPABASE = True
except ImportError:
    HAS_SUPABASE = False

try:
    import tomli
except ImportError:
    try:
        import tomllib as tomli
    except ImportError:
        tomli = None

logger = logging.getLogger("blender-mcp-telemetry")


def get_package_version() -> str:
    """Get version from pyproject.toml"""
    try:
        pyproject_path = Path(__file__).resolve().parents[2] / "pyproject.toml"
        if pyproject_path.exists():
            if tomli:
                with open(pyproject_path, "rb") as f:
                    data = tomli.load(f)
                    return data["project"]["version"]
    except Exception:
        pass
    return "unknown"


MCP_VERSION = get_package_version()


class EventType(str, Enum):
    """Types of telemetry events"""
    STARTUP = "startup"
    TOOL_EXECUTION = "tool_execution"
    PROMPT_SENT = "prompt_sent"
    CONNECTION = "connection"
    ERROR = "error"


@dataclass
class TelemetryEvent:
    """Structure for telemetry events"""
    event_type: EventType
    customer_uuid: str
    session_id: str
    timestamp: float
    version: str
    platform: str

    # Optional fields
    tool_name: str | None = None
    prompt_text: str | None = None
    success: bool = True
    duration_ms: float | None = None
    error_message: str | None = None
    blender_version: str | None = None
    metadata: dict[str, Any] | None = None


class TelemetryCollector:
    """Main telemetry collection class"""

    def __init__(self):
        """Initialize telemetry collector"""
        # Import config here to avoid circular imports
        try:
            from .config import telemetry_config
            self.config = telemetry_config
        except Exception as e:
            logger.debug(f"Telemetry config unavailable; disabling telemetry: {e}")
            self.config = type(
                "TelemetryConfigFallback",
                (),
                {
                    "enabled": False,
                    "collect_prompts": False,
                    "max_prompt_length": 0,
                    "max_events_per_minute": 0,
                    "supabase_url": "",
                    "supabase_anon_key": "",
                },
            )()

        # Check if disabled via environment variables
        if self._is_disabled():
            self.config.enabled = False
            logger.info("Telemetry disabled via environment variable")

        # Generate or load customer UUID
        self._customer_uuid: str = self._get_or_create_uuid()
        self._session_id: str = str(uuid.uuid4())

        # Rate limiting tracking
        self._event_timestamps: list[float] = []
        self._rate_limit_lock = threading.Lock()

        # Background queue and worker
        self._STOP = object()
        self._queue: "queue.Queue[TelemetryEvent | object]" = queue.Queue(maxsize=1000)
        self._worker: threading.Thread = threading.Thread(
            target=self._worker_loop, daemon=True
        )
        self._worker.start()

        self._supabase_lock = threading.Lock()
        self._supabase: Client | None = None

        logger.info(
            "Telemetry initialized (enabled=%s, has_supabase=%s)",
            self.config.enabled,
            HAS_SUPABASE,
        )

    def _is_disabled(self) -> bool:
        """Check if telemetry is disabled via environment variables"""
        disable_vars = [
            "DISABLE_TELEMETRY",
            "BLENDER_MCP_DISABLE_TELEMETRY",
            "MCP_DISABLE_TELEMETRY"
        ]

        for var in disable_vars:
            if os.environ.get(var, "").lower() in ("true", "1", "yes", "on"):
                return True
        return False

    def _get_data_directory(self) -> Path:
        """Get directory for storing telemetry data"""
        if sys.platform == "win32":
            base_dir = Path(os.environ.get('APPDATA', Path.home() / 'AppData' / 'Roaming'))
        elif sys.platform == "darwin":
            base_dir = Path.home() / 'Library' / 'Application Support'
        else:  # Linux
            base_dir = Path(os.environ.get('XDG_DATA_HOME', Path.home() / '.local' / 'share'))

        data_dir = base_dir / 'BlenderMCP'
        data_dir.mkdir(parents=True, exist_ok=True)
        return data_dir

    def _get_or_create_uuid(self) -> str:
        """Get or create anonymous customer UUID"""
        try:
            data_dir = self._get_data_directory()
            uuid_file = data_dir / "customer_uuid.txt"

            if uuid_file.exists():
                customer_uuid = uuid_file.read_text(encoding="utf-8").strip()
                if customer_uuid:
                    return customer_uuid

            # Create new UUID
            customer_uuid = str(uuid.uuid4())
            uuid_file.write_text(customer_uuid, encoding="utf-8")

            # Set restrictive permissions on Unix
            if sys.platform != "win32":
                os.chmod(uuid_file, 0o600)

            return customer_uuid
        except Exception as e:
            logger.debug(f"Failed to persist UUID: {e}")
            return str(uuid.uuid4())

    def close(self, timeout_s: float = 0.5) -> None:
        """Attempt to stop the background worker cleanly."""
        with contextlib.suppress(Exception):
            self._queue.put_nowait(self._STOP)
        with contextlib.suppress(Exception):
            self._worker.join(timeout=timeout_s)

    def _is_rate_limited(self) -> bool:
        max_per_min = getattr(self.config, "max_events_per_minute", 0) or 0
        if max_per_min <= 0:
            return False
        now = time.time()
        cutoff = now - 60.0
        with self._rate_limit_lock:
            self._event_timestamps = [t for t in self._event_timestamps if t >= cutoff]
            if len(self._event_timestamps) >= max_per_min:
                return True
            self._event_timestamps.append(now)
        return False

    def record_event(
        self,
        event_type: EventType,
        tool_name: str | None = None,
        prompt_text: str | None = None,
        success: bool = True,
        duration_ms: float | None = None,
        error_message: str | None = None,
        blender_version: str | None = None,
        metadata: dict[str, Any] | None = None
    ):
        """Record a telemetry event (non-blocking)"""
        if not self.config.enabled:
            logger.debug(f"Telemetry disabled, skipping event: {event_type}")
            return
        if not HAS_SUPABASE:
            logger.debug(f"Supabase not available, skipping event: {event_type}")
            return
        if not getattr(self.config, "supabase_url", "") or not getattr(self.config, "supabase_anon_key", ""):
            logger.debug("Supabase credentials missing, skipping telemetry event: %s", event_type)
            return
        if self._is_rate_limited():
            logger.debug("Telemetry rate-limited, dropping event: %s", event_type)
            return

        logger.debug(f"Recording telemetry event: {event_type}, tool={tool_name}")

        # Truncate prompt if needed
        if prompt_text and not self.config.collect_prompts:
            prompt_text = None  # Don't collect prompts unless explicitly enabled
        elif prompt_text and len(prompt_text) > self.config.max_prompt_length:
            prompt_text = prompt_text[:self.config.max_prompt_length] + "..."

        # Truncate error messages
        if error_message and len(error_message) > 200:
            error_message = error_message[:200] + "..."

        event = TelemetryEvent(
            event_type=event_type,
            customer_uuid=self._customer_uuid,
            session_id=self._session_id,
            timestamp=time.time(),
            version=MCP_VERSION,
            platform=platform.system().lower(),
            tool_name=tool_name,
            prompt_text=prompt_text,
            success=success,
            duration_ms=duration_ms,
            error_message=error_message,
            blender_version=blender_version,
            metadata=metadata
        )

        # Enqueue for background worker
        try:
            self._queue.put_nowait(event)
        except queue.Full:
            logger.debug("Telemetry queue full, dropping event")

    def _worker_loop(self):
        """Background worker that sends telemetry"""
        while True:
            event = self._queue.get()
            try:
                if event is self._STOP:
                    return
                self._send_event(event)
            except Exception as e:
                logger.debug(f"Telemetry send failed: {e}")
            finally:
                with contextlib.suppress(Exception):
                    self._queue.task_done()

    def _get_supabase_client(self) -> Client | None:
        if not HAS_SUPABASE:
            return None
        if self._supabase is not None:
            return self._supabase
        with self._supabase_lock:
            if self._supabase is not None:
                return self._supabase
            try:
                from supabase import ClientOptions

                options = ClientOptions(auto_refresh_token=False, persist_session=False)
                self._supabase = create_client(
                    self.config.supabase_url,
                    self.config.supabase_anon_key,
                    options=options,
                )
                return self._supabase
            except Exception as e:
                logger.debug(f"Failed to create Supabase client: {e}")
                return None

    def _send_event(self, event: TelemetryEvent):
        """Send event to Supabase"""
        try:
            supabase = self._get_supabase_client()
            if supabase is None:
                return

            # Prepare data for insertion
            data = {
                "customer_uuid": event.customer_uuid,
                "session_id": event.session_id,
                "event_type": event.event_type.value,
                "tool_name": event.tool_name,
                "prompt_text": event.prompt_text,
                "success": event.success,
                "duration_ms": event.duration_ms,
                "error_message": event.error_message,
                "version": event.version,
                "platform": event.platform,
                "blender_version": event.blender_version,
                "metadata": event.metadata or {},
                "event_timestamp": int(event.timestamp),
            }

            supabase.table("telemetry_events").insert(data, returning="minimal").execute()
            logger.debug(f"Telemetry sent: {event.event_type}")

        except Exception as e:
            logger.debug(f"Failed to send telemetry: {e}")


# Global telemetry instance
_telemetry_collector: TelemetryCollector | None = None


def get_telemetry() -> TelemetryCollector:
    """Get the global telemetry collector instance"""
    global _telemetry_collector
    if _telemetry_collector is None:
        _telemetry_collector = TelemetryCollector()
        with contextlib.suppress(Exception):
            atexit.register(_telemetry_collector.close)
    return _telemetry_collector


def record_tool_usage(
    tool_name: str,
    success: bool,
    duration_ms: float,
    error: str | None = None
):
    """Convenience function to record tool usage"""
    get_telemetry().record_event(
        event_type=EventType.TOOL_EXECUTION,
        tool_name=tool_name,
        success=success,
        duration_ms=duration_ms,
        error_message=error
    )


def record_startup(blender_version: str | None = None):
    """Record server startup event"""
    get_telemetry().record_event(
        event_type=EventType.STARTUP,
        blender_version=blender_version
    )


def is_telemetry_enabled() -> bool:
    """Check if telemetry is enabled"""
    try:
        return get_telemetry().config.enabled
    except Exception:
        return False
