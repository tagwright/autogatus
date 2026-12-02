"""Alert-channel routing: turn requested provider types into a Gatus ``alerts``
block, validated against the providers Gatus actually has configured.

autogatus never sends notifications itself. It only names Gatus alert providers
in the ``alerts:`` block of each endpoint/external-endpoint it writes. Gatus owns
the sending. The provider MUST be configured in Gatus's ``alerting:`` section for
anything to fire; these helpers derive that configured set so a label naming an
unconfigured provider is dropped with a warning instead of silently dying.
"""

from __future__ import annotations

import logging
import os
import re

import yaml

from .validate import ALERT_BOOL_FIELDS, ALERT_INT_FIELDS, int64_ok, reminder_ok

logger = logging.getLogger("autogatus")

# Values that mean "no alerts" when given to a *.alerts label/env.
_NONE = {"", "none", "false", "off", "no"}


def sanitize_description(text: str) -> str:
    """Gatus rejects a `"` or `\\` in an alert description and fails the whole
    config load, so scrub them from anything that flows into a description."""
    return (text or "").replace('"', "").replace("\\", "")


def parse_type_list(value):
    """Parse a comma list of provider types.

    Returns ``None`` when the value is absent (caller falls back to a default),
    or a list of type names. ``none``/empty/``false`` yield ``[]`` (explicitly no
    alerts). Order is preserved, duplicates removed.
    """
    if value is None:
        return None
    if str(value).strip().lower() in _NONE:
        return []
    seen = []
    for raw in str(value).split(","):
        t = raw.strip()
        if t and t not in seen:
            seen.append(t)
    return seen


def configured_providers(path: str, skip_basename: str = "") -> set:
    """Union of the keys under the top-level ``alerting:`` section across Gatus's
    config (a single file or a directory of merged files).

    Only KEYS (provider names) are read, never their values, so no secrets are
    touched or logged. Returns an empty set if nothing is readable.
    """
    if not path:
        return set()
    files = []
    if os.path.isdir(path):
        for root, _dirs, names in os.walk(path):
            for n in names:
                if n.endswith((".yaml", ".yml")) and n != skip_basename:
                    files.append(os.path.join(root, n))
    elif os.path.isfile(path):
        files = [path]
    else:
        return set()

    providers: set[str] = set()
    for fp in files:
        try:
            with open(fp) as f:
                data = yaml.safe_load(f) or {}
        except Exception as e:
            logger.debug("could not read gatus config %s: %s", fp, e)
            continue
        if isinstance(data, dict):
            alerting = data.get("alerting")
            if isinstance(alerting, dict):
                providers.update(str(k) for k in alerting.keys())
    return providers


def resolve_allowlist(gatus_config_path: str, env_types: list, skip_basename: str = "") -> tuple:
    """Return ``(allowlist_set, source_label)``.

    Precedence: providers configured in Gatus (primary) -> AUTOGATUS_ALERT_TYPES
    (fallback) -> ``{custom}`` (last resort).
    """
    configured = configured_providers(gatus_config_path, skip_basename=skip_basename)
    if configured:
        return configured, f"gatus-config ({gatus_config_path})"
    if env_types:
        return set(env_types), "AUTOGATUS_ALERT_TYPES"
    return {"custom"}, "default (custom)"


def build_alerts(types, description: str) -> list:
    """Build a list of Gatus alert dicts from provider type names."""
    desc = sanitize_description(description)
    return [{"type": t, "description": desc} for t in types]


# Gatus alert-object option fields, by coerced type. Only the options Gatus
# v5.36.0 has and autogatus knows are written, each checked against Gatus's own
# rules (validate.alert_problem). A bad value or an unknown option is dropped with
# a WARN and never reaches Gatus, whose config load would otherwise fail for the
# whole fleet (B5-P9). A new Gatus alert option needs a code change here.
# minimum-reminder-interval is a Gatus duration (time.Duration), so it stays a
# string and is NOT coerced to an int, otherwise a value like 10m would be
# dropped and 600 would decode as 600 nanoseconds.
_ALERT_INT_FIELDS = set(ALERT_INT_FIELDS)
_ALERT_BOOL_FIELDS = set(ALERT_BOOL_FIELDS)
_BOOL_TRUE = {"true", "1", "yes", "on"}
_BOOL_FALSE = {"false", "0", "no", "off"}
_INDEXED = re.compile(r"alerts\.(\d+)\.(.+)")
# The same pattern, for the tier-1 unconsumed-key check (labels.unconsumed_keys).
ALERT_INDEXED = _INDEXED


def _collect_indexed_alerts(fields: dict) -> dict:
    """Return ``{index: {subfield: value}}`` for ``alerts.<n>.<subfield>`` keys."""
    out: dict[int, dict] = {}
    for key, value in fields.items():
        m = _INDEXED.fullmatch(str(key))
        if m:
            out.setdefault(int(m.group(1)), {})[m.group(2)] = value
    return out


def _build_structured(
    indexed: dict, default_description: str, context: str, warn_unknown: bool = True
) -> list:
    alerts = []
    for idx in sorted(indexed):
        sub = indexed[idx]
        atype = str(sub.get("type", "")).strip()
        if not atype:
            logger.warning("alerts: %s: alert %d has no type, skipping it", context, idx)
            continue
        alert: dict = {"type": atype}
        for field, raw in sub.items():
            if field == "type":
                continue
            if field in _ALERT_INT_FIELDS:
                try:
                    number = int(str(raw).strip())
                except (TypeError, ValueError):
                    logger.warning(
                        "alerts: %s: alert %d %s=%r is not an int, ignoring the field",
                        context,
                        idx,
                        field,
                        raw,
                    )
                    continue
                if int64_ok(number):
                    alert[field] = number
                else:
                    logger.warning(
                        "alerts: %s: alert %d %s=%r is past a 64-bit int, ignoring the field",
                        context,
                        idx,
                        field,
                        raw,
                    )
            elif field in _ALERT_BOOL_FIELDS:
                low = str(raw).strip().lower()
                if low in _BOOL_TRUE:
                    alert[field] = True
                elif low in _BOOL_FALSE:
                    alert[field] = False
                else:
                    logger.warning(
                        "alerts: %s: alert %d %s=%r is not a bool, ignoring the field",
                        context,
                        idx,
                        field,
                        raw,
                    )
            elif field == "description":
                alert[field] = sanitize_description(str(raw))
            elif field == "minimum-reminder-interval":
                value = str(raw).strip()
                if reminder_ok(value):
                    alert[field] = value
                else:
                    logger.warning(
                        "alerts: %s: alert %d %s=%r is not a Go duration from 5m to 720h, "
                        "ignoring the field",
                        context,
                        idx,
                        field,
                        raw,
                    )
            elif warn_unknown:
                # Not an option autogatus knows (validate.ALERT_FIELDS). Dropped, so a typo
                # or a newer Gatus option can never fail the config load. A tier-1
                # label's caller passes warn_unknown=False, because its unconsumed-key
                # WARN (C12) is that label's one line.
                logger.warning(
                    "alerts: %s: alert %d option %s is not one autogatus knows, ignoring it",
                    context,
                    idx,
                    field,
                )
        alert.setdefault("description", sanitize_description(default_description))
        alerts.append(alert)
    return alerts


def parse_alerts(
    fields: dict, default_description: str, context: str = "alerts", warn_unknown: bool = True
):
    """Resolve one site's alert config into a list of Gatus alert dicts.

    Two forms are accepted at the same site:
      - structured: ``alerts.<n>.type`` plus ``.failure-threshold``,
        ``.success-threshold``, ``.send-on-resolved``, ``.description``
      - shorthand: ``alerts=custom,ntfy`` (each type gets a default alert)
    Structured wins when any ``alerts.<n>.*`` keys are present. Returns ``None``
    when no alert config is present (the caller applies its default), ``[]`` when
    explicitly silenced with a ``none`` scalar, or a list of alert dicts. An
    unknown option is dropped, with a WARN unless ``warn_unknown`` is False.
    """
    indexed = _collect_indexed_alerts(fields)
    if indexed:
        return _build_structured(indexed, default_description, context, warn_unknown)
    types = parse_type_list(fields.get("alerts"))
    if types is None:
        return None
    if not types:
        return []
    raw_desc = fields.get("alert-description")
    desc = sanitize_description(
        str(raw_desc).strip() if raw_desc not in (None, "") else default_description
    )
    return [{"type": t, "description": desc} for t in types]


# Remembers which (context, provider) drops we have already warned about, so an
# unconfigured provider warns once instead of every reconcile cycle. Cleared for a
# provider once it is kept again (it got configured), so a later drop re-warns.
_warned_drops: set = set()


def filter_alerts(alerts, allowlist: set, context: str) -> list:
    """Drop alerts whose provider type is not in ``allowlist``, warning once per
    (context, provider) rather than every cycle.

    ``alerts`` is a list of alert dicts. Returns the kept list (possibly empty).
    """
    if not alerts:
        return []
    kept: list[dict] = []
    dropped: list[dict] = []
    for a in alerts:
        (kept if a.get("type") in allowlist else dropped).append(a)
    # A provider that is kept again has recovered, so allow it to warn if it is
    # ever dropped later.
    for a in kept:
        _warned_drops.discard((context, a.get("type")))
    new_dropped = [a for a in dropped if (context, a.get("type")) not in _warned_drops]
    if new_dropped:
        names = ",".join(a.get("type", "?") for a in new_dropped)
        logger.warning(
            "alerts: dropping unconfigured provider(s) %s for %s (not in Gatus alerting config)",
            names,
            context,
        )
        for a in new_dropped:
            _warned_drops.add((context, a.get("type")))
    return kept
