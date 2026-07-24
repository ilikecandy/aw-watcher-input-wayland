"""Lightweight ActivityWatch HTTP client.

Sends heartbeat events to the ActivityWatch server.
No dependency on aw-client — uses plain requests.
"""

import json
import logging
import socket
import time
from datetime import datetime, timezone
from typing import Any

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

logger = logging.getLogger(__name__)


class AWClient:
    """Minimal ActivityWatch client for creating buckets and sending heartbeats."""

    def __init__(self, client_name: str, host: str = "localhost", port: int = 5600):
        self.client_name = client_name
        self.client_hostname = socket.gethostname()
        self.base_url = f"http://{host}:{port}/api/0"

        self._session = requests.Session()
        retry = Retry(total=5, backoff_factor=0.5, status_forcelist=[502, 503, 504])
        adapter = HTTPAdapter(max_retries=retry)
        self._session.mount("http://", adapter)

        self._bucket_id: str | None = None

    def wait_for_start(self, timeout: float = 30.0) -> bool:
        """Block until the ActivityWatch server is reachable."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                r = self._session.get(f"{self.base_url}/info", timeout=2)
                if r.status_code == 200:
                    logger.info("Connected to ActivityWatch server at %s", self.base_url)
                    return True
            except (requests.ConnectionError, requests.Timeout):
                pass
            time.sleep(1)
        logger.error("Could not connect to ActivityWatch server after %ss", timeout)
        return False

    def create_bucket(
        self,
        bucket_id: str,
        event_type: str,
        hostname: str | None = None,
    ) -> None:
        """Create a bucket on the server (idempotent)."""
        full_id = bucket_id
        self._bucket_id = full_id
        url = f"{self.base_url}/buckets/{full_id}"
        payload = {
            "client": self.client_name,
            "type": event_type,
            "hostname": hostname,
        }
        try:
            r = self._session.post(url, json=payload, timeout=5)
            if r.status_code in (200, 201):
                logger.info("Bucket ready: %s", full_id)
            else:
                logger.warning("Bucket create returned %s: %s", r.status_code, r.text[:200])
        except requests.RequestException as e:
            logger.warning("Failed to create bucket: %s", e)

    def heartbeat(
        self,
        bucket_id: str,
        event_data: dict[str, Any],
        timestamp: datetime | None = None,
        duration: float = 0.0,
        pulsetime: float = 0.0,
    ) -> None:
        """Send a heartbeat event to the ActivityWatch server.

        If pulsetime > 0, the event covers [timestamp, timestamp + pulsetime]
        and the next event will start from there.
        """
        if timestamp is None:
            timestamp = datetime.now(tz=timezone.utc)

        payload = {
            "timestamp": timestamp.isoformat(),
            "duration": duration,
            "data": event_data,
        }

        try:
            r = self._session.post(
                f"{self.base_url}/buckets/{bucket_id}/heartbeat?pulsetime={pulsetime}",
                json=payload,
                timeout=5,
            )
            if r.status_code not in (200, 201, 204):
                logger.warning("Heartbeat returned %s: %s", r.status_code, r.text)
        except requests.RequestException as e:
            logger.warning("Heartbeat failed: %s", e)
