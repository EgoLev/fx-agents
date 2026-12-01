"""Host admission rules for the filtering proxy: pure functions, standard library only.

Callers pass bare IPv6 addresses (no brackets); bracketed forms exist only inside allowed_hosts entries."""
import ipaddress
import re

DEFAULT_PORTS = (80, 443)


LABEL = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")
FORBIDDEN = set("@/?#\\:%[]") 


def normalize_host(host):
    """Return the one canonical form of a host name or bare IP literal (no brackets), or raise ValueError.

    The proxy must connect using this returned string, never the raw input: IDNA folding maps
    characters such as U+3002 and the German sharp s, so the raw string and the normalized one differ.
    Lower-case, one trailing dot removed, IDNA-encoded, every label [a-z0-9-]{1,63} without leading or
    trailing hyphen. Non-canonical IPv4 forms (0177.0.0.1, 2130706433, 0x7f.1) are refused: a host
    whose last label is all digits or starts with 0x is accepted only as a canonical IP literal."""
    if not isinstance(host, str) or not host or len(host) > 255:
        raise ValueError("host must be a non-empty string")
    if any(c.isspace() or c in FORBIDDEN and c != ":" or c == "\0" for c in host):
        raise ValueError("host contains a forbidden character")
    if ":" in host:
        try:
            return ipaddress.IPv6Address(host).compressed
        except ValueError:
            raise ValueError("malformed IPv6 address") from None
    host = host.lower()
    try:
        return ipaddress.IPv4Address(host).compressed
    except ValueError:
        pass
    if host.endswith("."):
        host = host[:-1]
    try:
        host = host.encode("idna").decode("ascii").lower()
    except UnicodeError:
        raise ValueError("malformed host") from None
    if not host or len(host) > 253:
        raise ValueError("malformed host")
    labels = host.split(".")
    if not all(LABEL.fullmatch(label) for label in labels):
        raise ValueError("malformed host label")
    if labels[-1].isdigit() or labels[-1].startswith("0x"):
        raise ValueError("numeric host names must be canonical IP literals")
    return host


def parse_entry(entry):
    """Split an allowed_hosts entry into (is_wildcard, host, port or None); ValueError when malformed."""
    if not isinstance(entry, str) or not entry or len(entry) > 255 or any(c.isspace() for c in entry):
        raise ValueError("allowed_hosts entries must be host names without spaces")
    if entry == "*":
        # Any public host name on ports 80 and 443 (for a command that
        # reads arbitrary web pages). Addresses that are not globally routable stay blocked by the proxy.
        return True, "", None
    port = None
    body = entry
    if body.startswith("["):
        end = body.find("]")
        if end < 0:
            raise ValueError("malformed IPv6 entry")
        host, rest = body[1:end], body[end + 1:]
        if rest:
            if not rest.startswith(":"):
                raise ValueError("malformed IPv6 entry")
            port = rest[1:]
        body = host
        try:
            ipaddress.IPv6Address(host)
        except ValueError:
            raise ValueError("malformed IPv6 entry") from None
    elif body.count(":") == 1:
        body, port = body.split(":")
    elif body.count(":") > 1:
        try:
            ipaddress.IPv6Address(body)
        except ValueError:
            raise ValueError("malformed entry") from None
    if port is not None:
        if not port.isascii() or not port.isdigit() or not 1 <= int(port) <= 65535:
            raise ValueError("port must be 1 to 65535")
        port = int(port)
    wildcard = body.startswith("*.")
    if wildcard:
        body = body[2:]
    if not body or "*" in body:
        raise ValueError("wildcard is allowed only as the leading label *.domain")
    host = normalize_host(body)
    if wildcard and (_is_ip(host) or host.count(".") < 1):
        raise ValueError("wildcard needs a domain of at least two labels, such as *.example.org")
    return wildcard, host, port


def canonical_entry(entry):
    """The normalized text of an allowed_hosts entry, so equivalent descriptors hash the same."""
    wildcard, host, port = parse_entry(entry)
    if wildcard and not host:
        return "*"
    if ":" in host:
        text = "[" + host + "]" if port is not None else host
    else:
        text = host
    return ("*." if wildcard else "") + text + (":%d" % port if port is not None else "")


def _is_ip(host):
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def host_allowed(host, port, entries):
    """True when host:port matches an entry. Wildcards match whole labels below the domain only,
    IP literals only match a literal entry, ports default to 80 and 443 unless the entry names one."""
    try:
        host = normalize_host(host)
    except ValueError:
        return False
    if type(port) is not int:
        return False
    literal = _is_ip(host)
    for entry in entries:
        try:
            wildcard, name, entry_port = parse_entry(entry)
        except ValueError:
            continue
        if (port != entry_port) if entry_port is not None else (port not in DEFAULT_PORTS):
            continue
        if wildcard and not name:
            if not literal:
                return True
        elif wildcard:
            if not literal and host.endswith("." + name):
                return True
        elif host == name:
            return True
    return False


def _embedded(ip):
    """IPv4 addresses embedded in an IPv6 address (mapped, 6to4, NAT64 64:ff9b::/96, IPv4-compatible ::/96)."""
    found = []
    if ip.ipv4_mapped is not None:
        found.append(ip.ipv4_mapped)
    if ip.sixtofour is not None:
        found.append(ip.sixtofour)
    top = int(ip) >> 32
    if top in (0, 0x0064FF9B0000000000000000):
        found.append(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF))
    return found


def address_blocked(address):
    """True for anything not globally routable (private, shared 100.64/10, loopback, link-local,
    multicast, unspecified, reserved), for unparsable input, and for IPv6 addresses that embed
    such an IPv4 address."""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return True
    if (not ip.is_global or ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast
            or ip.is_unspecified or ip.is_reserved):
        return True
    if ip.version == 6:
        return any(address_blocked(str(v4)) for v4 in _embedded(ip))
    return False
