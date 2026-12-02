"""Check every endpoint against Gatus v5.36.0's own rules before it is written.

Gatus refuses a config holding one endpoint it considers invalid, and on a
reload that refusal is a panic, so one bad label would take every endpoint in
the fleet down (#3494). autogatus checks each endpoint first and skips an
invalid one with a WARN (B5-R2). The rules are Gatus's, read from its source at
tag v5.36.0 (``config/endpoint/{common,endpoint,external_endpoint,condition}.go``
and ``alerting/alert/alert.go``) and from Go's ``net/url`` at the release the
v5.36.0 image was built with (go1.26.3). The Level 1 tests check this module
against vectors recorded from a real Gatus v5.36.0 (``tests/vectors/``).

On top of Gatus's rules sit autogatus's own bounds (B5-P6): a duration Gatus
parses must also be above 0 and at most 30 days.
"""

from __future__ import annotations

import ipaddress
import logging
import string

logger = logging.getLogger("autogatus")

_NS = 1
_US = 1_000 * _NS
_MS = 1_000 * _US
_S = 1_000 * _MS
_M = 60 * _S
_H = 60 * _M

# The 30-day ceiling on any duration autogatus writes (B5-P6).
MAX_DURATION_NS = 30 * 24 * _H
# Gatus: a non-zero external-endpoint heartbeat must be at least 10s.
MIN_HEARTBEAT_NS = 10 * _S
# Gatus: a non-zero alert minimum-reminder-interval must be at least 5m.
MIN_REMINDER_NS = 5 * _M
# Gatus: an endpoint with a [DOMAIN_EXPIRATION] condition needs an interval of 5m.
MIN_DOMAIN_EXPIRATION_INTERVAL_NS = 5 * _M
DOMAIN_EXPIRATION = "[DOMAIN_EXPIRATION]"

# Go's time.unitMap. Both micro signs are units.
_UNITS = {
    "ns": _NS,
    "us": _US,
    "µs": _US,  # micro sign
    "μs": _US,  # Greek small letter mu
    "ms": _MS,
    "s": _S,
    "m": _M,
    "h": _H,
}
_U63 = 1 << 63
_DIGITS = "0123456789"


def _leading_int(s: str) -> tuple[int, str] | None:
    """Go's time.leadingInt: the leading ASCII digits as an integer, None on
    overflow past 1<<63."""
    x = 0
    i = 0
    while i < len(s) and s[i] in _DIGITS:
        if x > _U63 // 10:
            return None
        x = x * 10 + ord(s[i]) - 48
        if x > _U63:
            return None
        i += 1
    return x, s[i:]


def _leading_fraction(s: str) -> tuple[int, float, str]:
    """Go's time.leadingFraction: digits after the point, stopping the value
    (not the scan) once it would overflow."""
    x = 0
    scale = 1.0
    overflow = False
    i = 0
    while i < len(s) and s[i] in _DIGITS:
        if not overflow:
            if x > (_U63 - 1) // 10:
                overflow = True
            else:
                y = x * 10 + ord(s[i]) - 48
                if y > _U63:
                    overflow = True
                else:
                    x = y
                    scale *= 10
        i += 1
    return x, scale, s[i:]


def go_duration_ns(s) -> int | None:
    """A port of Go's ``time.ParseDuration``: the duration in nanoseconds, or
    None where Go returns an error."""
    if not isinstance(s, str):
        return None
    neg = False
    if s and s[0] in "-+":
        neg = s[0] == "-"
        s = s[1:]
    if s == "0":
        return 0
    if s == "":
        return None
    d = 0
    while s:
        if not (s[0] == "." or s[0] in _DIGITS):
            return None
        before = len(s)
        lead = _leading_int(s)
        if lead is None:
            return None
        v, s = lead
        pre = before != len(s)
        f, scale, post = 0, 1.0, False
        if s and s[0] == ".":
            s = s[1:]
            before = len(s)
            f, scale, s = _leading_fraction(s)
            post = before != len(s)
        if not pre and not post:
            return None
        i = 0
        while i < len(s) and not (s[i] == "." or s[i] in _DIGITS):
            i += 1
        if i == 0:
            return None
        unit = _UNITS.get(s[:i])
        s = s[i:]
        if unit is None:
            return None
        if v > _U63 // unit:
            return None
        v *= unit
        if f > 0:
            v += int(float(f) * (float(unit) / scale))
            if v > _U63:
                return None
        d += v
        if d > _U63:
            return None
    if neg:
        return -d
    if d > _U63 - 1:
        return None
    return d


def valid_gatus_duration(value) -> bool:
    """A string Go's ``time.ParseDuration`` accepts, above 0 and at most 30
    days (the Vocabulary's "valid duration (Gatus-parsed)")."""
    ns = go_duration_ns(value)
    return ns is not None and 0 < ns <= MAX_DURATION_NS


# Gatus's Condition.Validate runs the condition's own evaluate, which needs one
# of these six comparators, each with a space on both sides, and adds no other
# error with no context (placeholder.go never errors without one).
_COMPARATORS = (" == ", " != ", " <= ", " >= ", " > ", " < ")


def condition_ok(condition) -> bool:
    """Whether Gatus's ``Condition.Validate`` accepts ``condition``."""
    return isinstance(condition, str) and any(op in condition for op in _COMPARATORS)


# Gatus's Endpoint.Type: the URL prefixes that give an endpoint a type. Anything
# else is TypeUNKNOWN ("unknown endpoint type"). DNS is typed by a dns: block,
# which no label can set. The match is case-sensitive.
URL_PREFIXES = (
    "tcp://",
    "sctp://",
    "udp://",
    "icmp://",
    "starttls://",
    "tls://",
    "http://",
    "https://",
    "grpc://",
    "grpcs://",
    "ws://",
    "wss://",
    "ssh://",
)

# Go's net/http validMethod: a non-empty RFC 7230 token.
_TOKEN = frozenset(string.ascii_letters + string.digits + "!#$%&'*+-.^_`|~")


def method_ok(method) -> bool:
    """Whether Go's ``http.NewRequest`` accepts ``method``."""
    return isinstance(method, str) and bool(method) and all(c in _TOKEN for c in method)


# Go's net/url, go1.26.3: the ASCII bytes a host (or an IPv6 zone) may hold
# unescaped, which is every byte shouldEscape(c, encodeHost) is false for.
_HOST_SAFE = frozenset((string.ascii_letters + string.digits + "-_.~!$&'()*+,;=:[]<>\"").encode())
_USERINFO_SAFE = frozenset(string.ascii_letters + string.digits + "-._:~!$&'()*+,;=%@")
_HEX = frozenset(b"0123456789abcdefABCDEF")


def _unhex(c: int) -> int:
    if 48 <= c <= 57:
        return c - 48
    if 97 <= c <= 102:
        return c - 87
    return c - 55


def _unescape(s: bytes, mode: str) -> tuple[bytes, str | None]:
    """Go's ``url.unescape`` for the modes that can fail: ``host``, ``zone``
    and any other (path, fragment, userinfo), which fail only on a bad escape."""
    i = 0
    n = len(s)
    while i < n:
        c = s[i]
        if c == 0x25:  # %
            if i + 2 >= n or s[i + 1] not in _HEX or s[i + 2] not in _HEX:
                return b"", f"invalid URL escape {s[i : i + 3].decode(errors='replace')!r}"
            if mode == "host" and _unhex(s[i + 1]) < 8 and s[i : i + 3] != b"%25":
                return b"", f"invalid URL escape {s[i : i + 3].decode()!r}"
            if mode == "zone":
                v = _unhex(s[i + 1]) << 4 | _unhex(s[i + 2])
                if s[i : i + 3] != b"%25" and v != 0x20 and v not in _HOST_SAFE:
                    return b"", f"invalid URL escape {s[i : i + 3].decode()!r}"
            i += 3
        else:
            if mode in ("host", "zone") and c < 0x80 and c not in _HOST_SAFE:
                return b"", f"invalid character {chr(c)!r} in host name"
            i += 1
    out = bytearray()
    i = 0
    while i < n:
        if s[i] == 0x25:
            out.append(_unhex(s[i + 1]) << 4 | _unhex(s[i + 2]))
            i += 3
        else:
            out.append(s[i])
            i += 1
    return bytes(out), None


def _valid_optional_port(port: bytes) -> bool:
    if not port:
        return True
    if port[:1] != b":":
        return False
    return all(48 <= b <= 57 for b in port[1:])


def _ipv6_literal_ok(text: bytes) -> bool:
    """netip.ParseAddr accepts it and it is not a plain IPv4 address. A zone
    follows the first ``%`` and must not be empty."""
    addr, sep, zone = text.partition(b"%")
    if sep and not zone:
        return False
    try:
        ipaddress.IPv6Address(addr.decode("ascii"))
    except (UnicodeDecodeError, ValueError):
        return False
    return True


def _parse_host(scheme: str, host: bytes) -> str | None:
    """Go's ``url.parseHost``, go1.26.3, as an error or None."""
    open_idx = host.rfind(b"[")
    if open_idx > 0:
        return "invalid IP-literal"
    if open_idx == 0:
        close_idx = host.rfind(b"]")
        if close_idx < 0:
            return "missing ']' in host"
        colon_port = host[close_idx + 1 :]
        if not _valid_optional_port(colon_port):
            return f"invalid port {colon_port.decode(errors='replace')!r} after host"
        hostname = host[1:close_idx]
        zone_idx = hostname.find(b"%25")
        if zone_idx >= 0:
            part, err = _unescape(hostname[:zone_idx], "host")
            if err:
                return err
            zone, err = _unescape(hostname[zone_idx:], "zone")
            if err:
                return err
            unescaped = part + zone
        else:
            unescaped, err = _unescape(hostname, "host")
            if err:
                return err
        if not _ipv6_literal_ok(unescaped):
            return "invalid host: not an IPv6 address"
        return None
    first = host.find(b":")
    if first != -1:
        last = host.rfind(b":")
        # Go 1.26 reads the port from the first colon for http and https
        # (urlstrictcolons), from the last colon for every other scheme.
        i = first if scheme in ("http", "https") else last
        colon_port = host[i:]
        if not _valid_optional_port(colon_port):
            return f"invalid port {colon_port.decode(errors='replace')!r} after host"
    _, err = _unescape(host, "host")
    return err


def _get_scheme(raw: str) -> tuple[str, str, str | None]:
    for i, c in enumerate(raw):
        if "a" <= c <= "z" or "A" <= c <= "Z":
            continue
        if "0" <= c <= "9" or c in "+-.":
            if i == 0:
                return "", raw, None
            continue
        if c == ":":
            if i == 0:
                return "", "", "missing protocol scheme"
            return raw[:i], raw[i + 1 :], None
        return "", raw, None
    return "", raw, None


def go_url_error(raw) -> str | None:
    """Go's ``url.Parse`` (go1.26.3), which Gatus's ``http.NewRequest`` runs on
    every endpoint's URL: the parse error, or None."""
    if not isinstance(raw, str):
        return "not text"
    u, _, frag = raw.partition("#")
    err = _parse(u)
    if err:
        return err
    if frag:
        _, err = _unescape(frag.encode(), "fragment")
    return err


def _parse(u: str) -> str | None:
    """Go's ``url.parse`` with viaRequest false: everything before the ``#``."""
    if any(c < " " or c == "\x7f" for c in u):
        return "invalid control character in URL"
    if u == "*":
        return None
    scheme, rest, err = _get_scheme(u)
    if err:
        return err
    scheme = scheme.lower()
    if rest.endswith("?") and rest.count("?") == 1:
        rest = rest[:-1]
    else:
        rest = rest.partition("?")[0]
    if not rest.startswith("/"):
        if scheme:
            return None  # opaque
        if ":" in rest.partition("/")[0]:
            return "first path segment in URL cannot contain colon"
    if (scheme or not rest.startswith("///")) and rest.startswith("//"):
        authority, rest = rest[2:], ""
        slash = authority.find("/")
        if slash >= 0:
            authority, rest = authority[:slash], authority[slash:]
        at = authority.rfind("@")
        host = authority if at < 0 else authority[at + 1 :]
        err = _parse_host(scheme, host.encode())
        if err:
            return err
        if at >= 0:
            userinfo = authority[:at]
            if not all(c in _USERINFO_SAFE for c in userinfo):
                return "net/url: invalid userinfo"
            for part in userinfo.split(":", 1):
                _, err = _unescape(part.encode(), "userinfo")
                if err:
                    return err
    _, err = _unescape(rest.encode(), "path")
    return err


# --- alerts, endpoints and external endpoints --------------------------------

ALERT_INT_FIELDS = ("failure-threshold", "success-threshold")
ALERT_BOOL_FIELDS = ("enabled", "send-on-resolved")
ALERT_FIELDS = frozenset(
    ("type", "description", "minimum-reminder-interval", *ALERT_INT_FIELDS, *ALERT_BOOL_FIELDS)
)
_INT64_MIN = -(1 << 63)
_INT64_MAX = (1 << 63) - 1


def int64_ok(value) -> bool:
    """An integer Gatus can decode into a Go int (int64 here)."""
    return (
        isinstance(value, int)
        and not isinstance(value, bool)
        and (_INT64_MIN <= value <= _INT64_MAX)
    )


def reminder_ok(value) -> bool:
    """A minimum-reminder-interval Gatus accepts that is also a valid duration
    (Gatus-parsed): from 5m up to 30 days."""
    ns = go_duration_ns(value)
    return valid_gatus_duration(value) and ns is not None and ns >= MIN_REMINDER_NS


def alert_problem(alert) -> str | None:
    """Why Gatus would refuse this alert (``Alert.ValidateAndSetDefaults`` and
    the YAML decode of its typed fields), or None."""
    if not isinstance(alert, dict):
        return "an alert is not a mapping"
    atype = alert.get("type")
    if not isinstance(atype, str) or not atype:
        return "an alert has no type"
    for field, value in alert.items():
        if field not in ALERT_FIELDS:
            return f"alert {atype} has an option autogatus does not know: {field}"
        if field in ALERT_INT_FIELDS and not int64_ok(value):
            return f"alert {atype} {field} {value!r} is not a 64-bit integer"
        if field in ALERT_BOOL_FIELDS and not isinstance(value, bool):
            return f"alert {atype} {field} {value!r} is not true or false"
        if field == "minimum-reminder-interval" and not reminder_ok(value):
            return f"alert {atype} minimum-reminder-interval {value!r} is not from 5m to 720h"
        if field == "description" and (not isinstance(value, str) or '"' in value or "\\" in value):
            return f'alert {atype} description holds " or \\'
    return None


def _name_group_problem(name, group) -> str | None:
    if not isinstance(name, str) or not name:
        return "no name"
    if not isinstance(group, str):
        return "the group is not text"
    if '"' in name or "\\" in name or '"' in group or "\\" in group:
        return 'the name or group holds " or \\'
    return None


def _alerts_problem(alerts) -> str | None:
    if alerts is None:
        return None
    if not isinstance(alerts, list):
        return "alerts is not a list"
    for alert in alerts:
        problem = alert_problem(alert)
        if problem:
            return problem
    return None


def tier1_problem(endpoint: dict) -> str | None:
    """Why Gatus v5.36.0 would refuse this tier-1 endpoint, or None. The order
    follows Gatus's own ``Endpoint.ValidateAndSetDefaults``."""
    problem = _name_group_problem(endpoint.get("name"), endpoint.get("group", ""))
    if problem:
        return problem
    problem = _alerts_problem(endpoint.get("alerts"))
    if problem:
        return problem
    url = endpoint.get("url")
    if not isinstance(url, str) or not url:
        return "no url"
    interval = endpoint.get("interval")
    interval_ns = go_duration_ns(interval)
    if interval_ns is None or not valid_gatus_duration(interval):
        return f"interval {interval!r} is not a Go duration above 0 and at most 720h"
    conditions = endpoint.get("conditions")
    if not conditions:
        return f"no condition, and autogatus has no default one for {url!r}"
    if not isinstance(conditions, list):
        return "conditions is not a list"
    for condition in conditions:
        if not isinstance(condition, str):
            return f"condition {condition!r} is not text"
        if DOMAIN_EXPIRATION in condition and interval_ns < MIN_DOMAIN_EXPIRATION_INTERVAL_NS:
            return f"a {DOMAIN_EXPIRATION} condition needs an interval of at least 5m"
        if not condition_ok(condition):
            return (
                f"condition {condition!r} does not match '<VALUE> <COMPARATOR> <VALUE>' "
                "(==, !=, <, <=, > or >= with a space on each side)"
            )
    if not url.startswith(URL_PREFIXES):
        return f"url {url!r} does not start with a scheme Gatus knows (http://, tcp://, ...)"
    method = endpoint.get("method", "")
    if method != "" and not method_ok(method):
        return f"method {method!r} is not an HTTP method token"
    err = go_url_error(url)
    if err:
        return f"url {url!r} does not parse: {err}"
    return None


def tier2_problem(declaration: dict) -> str | None:
    """Why Gatus v5.36.0 would refuse this external endpoint, or None."""
    problem = _name_group_problem(declaration.get("name"), declaration.get("group", ""))
    if problem:
        return problem
    problem = _alerts_problem(declaration.get("alerts"))
    if problem:
        return problem
    token = declaration.get("token")
    if not isinstance(token, str) or not token:
        return "no push token"
    heartbeat = (declaration.get("heartbeat") or {}).get("interval")
    ns = go_duration_ns(heartbeat)
    if ns is None or not valid_gatus_duration(heartbeat) or ns < MIN_HEARTBEAT_NS:
        return f"heartbeat {heartbeat!r} is not a Go duration from 10s to 720h"
    if "enabled" in declaration and not isinstance(declaration["enabled"], bool):
        return "enabled is not true or false"
    return None


class SkipNotes:
    """One WARN per (container name, endpoint, reason) for as long as the cause
    lasts. ``begin`` and ``end`` bracket a cycle, and a tuple not seen in a
    cycle is forgotten, so a fixed label that breaks again warns again and a
    removed container's record goes with it."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self._live: set[tuple[str, str, str]] = set()
        self._seen: set[tuple[str, str, str]] = set()

    def begin(self) -> None:
        self._seen = set()

    def skip(self, container: str, endpoint: str, reason: str) -> None:
        tag = (container, endpoint, reason)
        self._seen.add(tag)
        if tag in self._live:
            return
        self._live.add(tag)
        logger.warning("skipped %s on %s: %s", endpoint, container, reason)

    def end(self) -> None:
        self._live &= self._seen
