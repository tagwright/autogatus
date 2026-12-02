"""Gather endpoints from running Docker containers and write the Gatus file."""

from __future__ import annotations

import logging
import os
import tempfile

from .alerts import filter_alerts
from .gatuskey import CollisionNotes, KeyOwners, gatus_key
from .labels import parse_container_endpoints, unconsumed_keys
from .lifecycle import AUTO_REMOVE_LOG, DONE_LOG
from .offline import (
    BAD_VALUE_LOG,
    INVALID,
    LIVE,
    LIVE_LOG,
    NONE,
    OFFLINE_LABEL,
    PARKED,
    PARKED_LOG,
    RAN,
    RAN_LOG,
    classify,
    parse_offline,
)
from .render import render, render_stable
from .validate import SkipNotes, tier1_problem

logger = logging.getLogger("autogatus")


# An unexpected error while building one container's endpoints or checks. The
# cycle goes on for every other container (C6).
CONTAINED_LOG = "container %s: %s: %s while building its endpoints, skipped this cycle"


class DockerListError(Exception):
    """The Docker daemon could not be listed this cycle.

    Raised instead of returning an empty result so the caller keeps the last-good
    generated config rather than writing an empty one (which would make Gatus drop
    every endpoint and its alerts during a transient daemon hiccup).
    """


def _container_id(container) -> str:
    return getattr(container, "id", None) or container.name


class OfflineNotes:
    """Logs what the ``autogatus.offline`` label is doing, once each.

    Parked is logged at INFO once per container id, live (drift) and ran at WARN
    once per container id, and an invalid value at WARN once per container name
    and value. A recreate gives the container a new id, so each new container is
    logged afresh. Every set is pruned to the containers that still exist.

    This runs on the tier-1 pass, which lists every container on every cycle
    whether or not container monitoring is on, so drift on a container with no
    liveness endpoint (excluded, opted out, or monitoring off) still shows up as
    its WARN line.
    """

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self._parked: set[str] = set()
        self._live: set[str] = set()
        self._ran: set[str] = set()
        self._invalid: set[tuple[str, str]] = set()

    def observe(self, container) -> str:
        """Classify one container and log it if this is news. Returns the class."""
        labels = container.labels or {}
        raw = labels.get(OFFLINE_LABEL)
        if raw is None:
            return NONE
        name = container.name
        attrs = getattr(container, "attrs", None)
        oclass = classify(labels, attrs)
        if oclass == NONE and parse_offline(raw) == INVALID:
            tag = (name, str(raw))
            if tag not in self._invalid:
                logger.warning(BAD_VALUE_LOG, raw, name)
                self._invalid.add(tag)
            return NONE
        cid = _container_id(container)
        if oclass == PARKED and cid not in self._parked:
            logger.info(PARKED_LOG, name)
            self._parked.add(cid)
        elif oclass == LIVE and cid not in self._live:
            state = ((attrs or {}).get("State") or {}).get("Status")
            logger.warning(LIVE_LOG, name, state)
            self._live.add(cid)
        elif oclass == RAN and cid not in self._ran:
            logger.warning(RAN_LOG, name)
            self._ran.add(cid)
        return oclass

    def prune(self, containers) -> None:
        ids = {_container_id(c) for c in containers}
        names = {c.name for c in containers}
        self._parked &= ids
        self._live &= ids
        self._ran &= ids
        self._invalid = {t for t in self._invalid if t[0] in names}


class DoneNotes:
    """Logs a finished one-shot once per container id (HRN-D5). A recreate gives
    a new id, so it is logged afresh, and the record is pruned to the containers
    that still exist. It only suppresses a repeat line, so a restart starting it
    empty changes nothing but one INFO line."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self._logged: set[str] = set()

    def observe(self, container, policy: str) -> None:
        cid = _container_id(container)
        if cid not in self._logged:
            logger.info(DONE_LOG, container.name, policy)
            self._logged.add(cid)

    def prune(self, containers) -> None:
        self._logged &= {_container_id(c) for c in containers}


class AutoRemoveNotes(DoneNotes):
    """Logs a skipped auto-removed container once per container id (C28). Same
    record and prune as ``DoneNotes``: a new id is logged afresh, and the record
    is pruned to the containers that still exist."""

    def observe(self, container, policy: str = "") -> None:
        cid = _container_id(container)
        if cid not in self._logged:
            logger.info(AUTO_REMOVE_LOG, container.name)
            self._logged.add(cid)


# One per process, like the alert-drop warnings. A restart starts it empty.
offline_notes = OfflineNotes()
done_notes = DoneNotes()
auto_remove_notes = AutoRemoveNotes()
# The tier-1 endpoints skipped as invalid, warned once each while the cause lasts.
tier1_skips = SkipNotes()
# The tier-1 endpoints that lost their Gatus key to another tier-1 endpoint (C11).
tier1_collisions = CollisionNotes()

UNCONSUMED_LOG = (
    "unconsumed label %s on %s (endpoint %s): autogatus does not read it, so Gatus never sees it"
)


class UnconsumedNotes:
    """One WARN per (container name, label key) for each ``gatus.*`` label
    tier-1 parsing does not read (C12), for as long as the label is there.
    ``begin`` and ``end`` bracket a cycle, and a pair not seen in a cycle is
    forgotten, so a removed container's record goes with it and a label that
    comes back warns again."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self._live: set[tuple[str, str]] = set()
        self._seen: set[tuple[str, str]] = set()

    def begin(self) -> None:
        self._seen = set()

    def observe(self, container: str, found) -> None:
        for key, ref in found:
            tag = (container, key)
            self._seen.add(tag)
            if tag in self._live:
                continue
            self._live.add(tag)
            logger.warning(UNCONSUMED_LOG, key, container, ref or "none")

    def end(self) -> None:
        self._live &= self._seen


unconsumed_notes = UnconsumedNotes()


def list_containers(client) -> list:
    """The one container listing a cycle makes (``_tick`` shares it between the
    tiers). Raises ``DockerListError`` if the daemon cannot be listed."""
    try:
        return client.containers.list(all=True, ignore_removed=True)
    except Exception as e:
        raise DockerListError(str(e)) from e


def gather_endpoints(
    client,
    default_group: str = "",
    allowlist=None,
    containers: list | None = None,
    claims: dict | None = None,
) -> list:
    """Compile endpoints from every gatus-enabled container that still exists.

    Lists all containers, not just running ones, so a labeled service that
    crashes or is stopped keeps its endpoint and Gatus fails the probe and alerts.
    A container removed from the daemon drops out on its own. An endpoint Gatus
    would refuse (``validate.tier1_problem``, a missing url included) is skipped
    with one WARN while the cause lasts, and its siblings are still written. Any
    other error building one container's endpoints is logged with its name and
    skips only that container this cycle. Requested alert channels are filtered against
    ``allowlist`` (the providers Gatus has configured); unconfigured ones are
    dropped with a warning. A parked container (``autogatus.offline``) keeps its
    endpoints, still probed and still enabled, with no alerts, so they page
    nobody. Raises ``DockerListError`` if the daemon cannot be listed, so the
    caller can keep the last config. ``containers`` is a listing the caller already
    took (``list_containers``), so one cycle lists once. With None it lists here.

    No two returned endpoints share a Gatus key (C11). Containers are taken in
    name order and each one's endpoints in ``gatus.<id>`` order, so the lower
    container name keeps a key, then the lower id. A loser is skipped with one
    WARN. ``claims``, when given, is filled with every key the result holds, as
    ``{key: (<group>/<name>, container)}``, for the auto endpoints to yield to.
    """
    if containers is None:
        containers = list_containers(client)
    endpoints = []
    owners = KeyOwners(tier1_collisions)
    tier1_skips.begin()
    tier1_collisions.begin()
    unconsumed_notes.begin()
    for container in sorted(containers, key=lambda c: str(getattr(c, "name", ""))):
        name = getattr(container, "name", "?")
        try:
            found = _container_endpoints(container, default_group, allowlist)
        except Exception as e:  # one container's error never stops the others (C6)
            logger.warning(CONTAINED_LOG, name, type(e).__name__, e)
            continue
        for ep in found:
            ref = f"{ep['group']}/{ep['name']}"
            if owners.claim(gatus_key(ep["group"], ep["name"]), ref, name):
                endpoints.append(ep)
    tier1_skips.end()
    tier1_collisions.end()
    unconsumed_notes.end()
    offline_notes.prune(containers)
    if claims is not None:
        claims.update(owners.owners)
    return endpoints


def _container_endpoints(container, default_group: str, allowlist) -> list:
    """One container's valid tier-1 endpoints, each invalid one skipped."""
    labels = container.labels or {}
    name = container.name
    unconsumed_notes.observe(name, unconsumed_keys(labels, name, default_group))
    parked = offline_notes.observe(container) == PARKED
    found, missing = parse_container_endpoints(
        labels, container_name=name, default_group=default_group
    )
    for endpoint_id, ref in missing:
        tier1_skips.skip(name, ref, f"no gatus.{endpoint_id}.url")
    kept = []
    for ep in found:
        if parked:
            ep.pop("alerts", None)
        elif allowlist is not None and "alerts" in ep:
            allowed = filter_alerts(ep["alerts"], allowlist, f"{ep['group']}/{ep['name']}")
            if allowed:
                ep["alerts"] = allowed
            else:
                ep.pop("alerts")
        problem = tier1_problem(ep)
        if problem:
            tier1_skips.skip(name, f"{ep.get('group', '')}/{ep.get('name', '')}", problem)
            continue
        kept.append(ep)
    if kept:
        logger.debug("container %s -> %d endpoint(s)", name, len(kept))
    return kept


def _fsync_dir(directory: str) -> None:
    """fsync a directory so a rename inside it survives a power cut."""
    try:
        dfd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(dfd)
    except OSError:
        pass
    finally:
        os.close(dfd)


def _atomic_write(path: str, content: str) -> None:
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".autogatus-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        # fsync the directory so the rename itself is durable, not just the data.
        # A hard power cut mid-cycle otherwise risks a truncated or empty file.
        _fsync_dir(directory)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


class Writer:
    """Writes the Gatus file only when the meaningful content changes.

    Change detection ignores the timestamp header (via ``render_stable``) so an
    unchanged cluster never rewrites the file and never triggers a Gatus reload.
    """

    def __init__(self, output_path: str):
        self.output_path = output_path
        self._last_stable: str | None = None

    def reconcile(self, endpoints: list, external_endpoints: list | None = None) -> bool:
        external_endpoints = external_endpoints or []
        stable = render_stable(endpoints, external_endpoints)
        if stable == self._last_stable:
            return False
        _atomic_write(self.output_path, render(endpoints, external_endpoints))
        self._last_stable = stable
        logger.info(
            "wrote %d endpoint(s) + %d external endpoint(s) to %s",
            len(endpoints),
            len(external_endpoints),
            self.output_path,
        )
        return True
