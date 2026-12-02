"""Push external-endpoint statuses to a Gatus instance."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Iterable

import requests

logger = logging.getLogger("autogatus")

# Gatus checks its config about every 30 s, so a key that has been in the
# written file for two checks and still 404s is not "not loaded yet" (C10).
REGISTER_WINDOW = 60.0


class GatusPusher:
    def __init__(
        self,
        base_url: str,
        token: str,
        timeout: float = 15.0,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout
        # The push pool has 8 workers sharing this session (C26), so its
        # connection pool holds 8 connections.
        self._session = requests.Session()
        adapter = requests.adapters.HTTPAdapter(pool_connections=1, pool_maxsize=8)
        self._session.mount("http://", adapter)
        self._session.mount("https://", adapter)
        self._clock = clock
        # key -> when it was first seen in the written file, and the keys whose
        # late 404 has been warned since their last successful push.
        # The pool's workers all read and write them, so a lock holds both.
        self._lock = threading.Lock()
        self._written: dict[str, float] = {}
        self._warned_404: set[str] = set()

    def mark_written(self, keys: Iterable[str]) -> None:
        """Record the keys the generated file now holds. A key keeps the time
        it first appeared, and a key no longer in the file is forgotten."""
        now = self._clock()
        with self._lock:
            self._written = {k: self._written.get(k, now) for k in keys}
            self._warned_404 &= set(self._written)

    def push(self, key: str, success: bool, error: str = "", duration=None) -> bool:
        """POST one status. ``key`` is the external endpoint key (group_name).

        Gatus takes ``duration`` as a Go duration; we send it in milliseconds
        (e.g. ``42ms``) so a percentage headline reads as "42" on the graph.
        A 404 means Gatus has not loaded the declaration yet (freshly added
        container); the caller simply retries next cycle. Once the key has been
        in the written file for more than ``REGISTER_WINDOW`` seconds, a 404 is
        a WARN instead, once per key until a push to it succeeds (C10).
        """
        params = {"success": "true" if success else "false"}
        if error:
            params["error"] = error[:500]
        if duration is not None:
            params["duration"] = f"{int(round(float(duration)))}ms"
        url = f"{self.base_url}/api/v1/endpoints/{key}/external"
        try:
            resp = self._session.post(
                url,
                params=params,
                headers={"Authorization": f"Bearer {self.token}"},
                timeout=self.timeout,
            )
        except Exception as e:
            logger.warning("push failed for %s: %s", key, e)
            return False
        if resp.status_code == 200:
            with self._lock:
                self._warned_404.discard(key)
            return True
        if resp.status_code == 404:
            with self._lock:
                since = self._written.get(key)
                late = since is not None and self._clock() - since > REGISTER_WINDOW
                first = late and key not in self._warned_404
                if late:
                    self._warned_404.add(key)
            if late and since is not None:
                if first:
                    logger.warning(
                        "push %s -> HTTP 404 %.0fs after it was written: Gatus has not "
                        "loaded this endpoint (an invalid config it refused, or a key "
                        "mismatch), so its results are not recorded",
                        key,
                        self._clock() - since,
                    )
                return False
            logger.debug("endpoint %s not registered yet (will retry)", key)
            return False
        logger.warning("push %s -> HTTP %s: %s", key, resp.status_code, resp.text[:120])
        return False
