"""mdns — minimal mDNS/DNS-SD client for IPP printer discovery (stdlib only).

The codec half (build_query / parse_messages / resolve) is pure and unit
tested offline; browse() is the thin UDP-multicast wrapper around them.
No avahi, no external resolver, no dependencies.
"""
import socket, struct, time

QTYPE_A, QTYPE_PTR, QTYPE_TXT = 1, 12, 16
QTYPE_AAAA, QTYPE_SRV = 28, 33
CLASS_IN = 1
MCAST_GROUP, MCAST_PORT = "224.0.0.251", 5353

IPPS, IPP = "_ipps._tcp.local.", "_ipp._tcp.local."
SERVICES = {IPPS: True, IPP: False}      # service type -> default tls hint
DEFAULT_PATH = "/ipp/print"


def _encode_name(name):
    """Wire encoding of a dotted name (uncompressed)."""
    out = b""
    for label in name.strip(".").split("."):
        if not label:
            continue
        b = label.encode("utf-8", "replace")
        out += bytes([len(b) & 0x3F]) + b
    return out + b"\x00"


def build_query(name=IPPS, txid=0):
    """PTR (QTYPE 12) / QCLASS IN query for one name, or a tuple of names
    packed as multiple questions in a single packet. txid is the DNS
    transaction id (mDNS queries usually use 0)."""
    names = (name,) if isinstance(name, str) else tuple(name)
    qd = b""
    for n in names:
        qd += _encode_name(n) + struct.pack(">HH", QTYPE_PTR, CLASS_IN)
    return struct.pack(">HHHHHH", txid & 0xFFFF, 0, len(names), 0, 0, 0) + qd


def _read_name(data, off):
    """Read a possibly-compressed DNS name (0xC0 pointers). Returns
    (name, end); name keeps source case and carries a trailing dot;
    end is the offset just past the name field in the record stream
    (after the 2-byte pointer for compressed names). (None, None) on
    truncation or malformed labels — callers stop, they never crash."""
    labels, end, jumps = [], None, 0
    while True:
        if off >= len(data):
            return None, None
        ln = data[off]
        if ln == 0:
            off += 1
            if end is None:
                end = off
            break
        if ln & 0xC0 == 0xC0:                      # compression pointer
            if off + 1 >= len(data):
                return None, None
            ptr = ((ln & 0x3F) << 8) | data[off + 1]
            if end is None:
                end = off + 2
            jumps += 1
            if jumps > 32 or ptr >= len(data):     # loop / out of range
                return None, None
            off = ptr
            continue
        if ln & 0xC0:                              # reserved label type
            return None, None
        off += 1
        if off + ln > len(data):
            return None, None
        labels.append(data[off:off + ln].decode("utf-8", "replace"))
        off += ln
    return ".".join(labels) + ".", end


def _parse_txt(rdata):
    """TXT rdata (length-prefixed strings) -> {key_lower: value}."""
    props, i = {}, 0
    while i < len(rdata):
        ln = rdata[i]
        i += 1
        if i + ln > len(rdata):
            break                                  # truncated tail
        k, _, v = rdata[i:i + ln].decode("utf-8", "replace").partition("=")
        i += ln
        props[k.strip().lower()] = v
    return props


def _rr(name, rtype, rdata, msg, rd_off):
    """One resource record -> dict, or None when uninteresting/unparsable.
    Pointers in rdata resolve against the whole message, hence msg+rd_off."""
    if rtype == QTYPE_PTR:
        target, _ = _read_name(msg, rd_off)
        return None if target is None else {"type": "PTR", "name": name,
                                            "target": target}
    if rtype == QTYPE_SRV:
        if len(rdata) < 6:
            return None
        port = struct.unpack(">H", rdata[4:6])[0]
        target, _ = _read_name(msg, rd_off + 6)    # SRV target is compressed
        return None if target is None else {"type": "SRV", "name": name,
                                            "target": target, "port": port}
    if rtype == QTYPE_A and len(rdata) == 4:
        return {"type": "A", "name": name,
                "addr": socket.inet_ntop(socket.AF_INET, rdata)}
    if rtype == QTYPE_AAAA and len(rdata) == 16:
        return {"type": "AAAA", "name": name,
                "addr": socket.inet_ntop(socket.AF_INET6, rdata)}
    if rtype == QTYPE_TXT:
        return {"type": "TXT", "name": name, "props": _parse_txt(rdata)}
    return None


def _parse_one(buf, pos=0):
    """Parse one DNS message at buf[pos:] -> (records, bytes_consumed).
    bytes_consumed is None when the buffer ran out mid-message: the records
    parsed so far are still returned (truncation tolerance)."""
    if len(buf) - pos < 12:
        return [], None
    qd, an, ns, ar = struct.unpack(">4xHHHH", buf[pos:pos + 12])
    off = pos + 12
    for _ in range(qd):                            # skip questions
        _, end = _read_name(buf, off)
        if end is None or end + 4 > len(buf):
            return [], None                        # framing lost
        off = end + 4
    recs = []
    for _ in range(an + ns + ar):
        name, end = _read_name(buf, off)
        if end is None or end + 10 > len(buf):
            return recs, None
        rtype, _, _, rdlen = struct.unpack(">HHIH", buf[end:end + 10])
        rd_off = end + 10
        stop = rd_off + rdlen
        if stop > len(buf):
            return recs, None
        rec = _rr(name, rtype, buf[rd_off:stop], buf, rd_off)
        if rec:
            recs.append(rec)
        off = stop
    return recs, off - pos


def parse_messages(data):
    """Records from one or more DNS messages: a bytes buffer holding
    concatenated messages, or an iterable of per-datagram bytes objects.
    Truncated tails are dropped; never raises."""
    chunks = [data] if isinstance(data, (bytes, bytearray)) else [bytes(d) for d in data]
    out = []
    for buf in chunks:
        buf = bytes(buf)
        pos = 0
        while True:
            recs, used = _parse_one(buf, pos)
            out.extend(recs)
            if used is None:
                break
            pos += used
    return out


def _txt_bool(v):
    """TXT flag value -> True/False, or None when absent/unparseable.
    A bare key (empty value) counts as true."""
    if v is None:
        return None
    v = v.strip().lower()
    if v in ("", "true", "1", "yes", "on"):
        return True
    if v in ("false", "0", "no", "off"):
        return False
    return None


def resolve(records):
    """Follow PTR -> SRV -> A/AAAA chains found in records.
    Returns (instance_name, host, port, tls_hint, path) tuples: tls_hint
    from the instance TXT 'ipp_tls' when present, else the answering
    service type (_ipps._tcp -> True); path from TXT 'rp' when present,
    else /ipp/print. IPv4 preferred over IPv6; duplicates dropped."""
    srv, v4, v6, txt, ptrs = {}, {}, {}, {}, []
    for r in records:
        name = r["name"].lower()
        if r["type"] == "PTR":
            if name in SERVICES:
                ptrs.append((name, r["target"]))
        elif r["type"] == "SRV":
            srv.setdefault(name, (r["target"], r["port"]))
        elif r["type"] == "A":
            v4.setdefault(name, r["addr"])
        elif r["type"] == "AAAA":
            v6.setdefault(name, r["addr"])
        elif r["type"] == "TXT":
            txt.setdefault(name, {}).update(r["props"])
    out, seen = [], set()
    for service, instance in sorted(ptrs):
        hit = srv.get(instance.lower())
        if not hit:
            continue
        target, port = hit
        host = v4.get(target.lower()) or v6.get(target.lower())
        if not host:
            continue
        props = txt.get(instance.lower(), {})
        hint = _txt_bool(props.get("ipp_tls"))
        if hint is None:
            hint = SERVICES[service]
        path = "/" + props["rp"].lstrip("/") if props.get("rp") else DEFAULT_PATH
        key = (instance.lower(), host, port, hint, path)
        if key in seen:
            continue
        seen.add(key)
        out.append((instance, host, port, hint, path))
    return out


def _mcast_socket():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    if hasattr(socket, "SO_REUSEPORT"):            # Linux/macOS; else skip
        try:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        except OSError:
            pass
    s.bind(("", MCAST_PORT))                       # answers arrive here
    return s


def browse(timeout=2.0, names=(IPPS, IPP), sock=None, clock=time.monotonic):
    """Send a PTR query for both IPP service types to the mDNS multicast
    group, listen `timeout` seconds, return resolve() over what answered.
    sock is injectable for tests (no real network); any socket error
    yields [] — the caller's message is that mDNS may be blocked."""
    own = sock is None
    s = sock
    try:
        if own:
            s = _mcast_socket()
        s.settimeout(min(timeout, 0.5))
        s.sendto(build_query(names), (MCAST_GROUP, MCAST_PORT))
    except OSError:
        if own and s is not None:
            try:
                s.close()
            except OSError:
                pass
        return []
    end = clock() + timeout
    msgs = []
    try:
        while True:
            left = end - clock()
            if left <= 0:
                break
            try:
                s.settimeout(min(left, 0.5))
                chunk, _ = s.recvfrom(65535)
            except (socket.timeout, TimeoutError):
                if own:
                    continue                       # real socket: hold the wall deadline
                break                              # injected: stream drained
            except OSError:
                break
            msgs.append(chunk)
    finally:
        if own:
            try:
                s.close()
            except OSError:
                pass
    return resolve(parse_messages(msgs))
