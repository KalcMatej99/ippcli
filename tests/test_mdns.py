"""Offline unit tests for src/mdns.py — pure, no sockets.

Covers build_query byte layout (single/two-question, txid), parse_messages
over hand-built responses with DNS name compression (0xC0 pointers),
multi-message buffers, truncation tolerance, TXT ipp_tls/rp parsing, and
the browse() flow driven by an injected fake socket.
"""
import socket, struct

import mdns


def enc(name):
    """Uncompressed DNS name wire encoding."""
    out = b""
    for label in name.rstrip(".").split("."):
        out += bytes([len(label)]) + label.encode()
    return out + b"\x00"


def ptr(off):
    return struct.pack(">H", 0xC000 | off)


def rr(name_bytes, rtype, rdata):
    return name_bytes + struct.pack(">HHIH", rtype, 1, 120, len(rdata)) + rdata


def hdr(qd, an, txid=0, flags=0x8400):
    return struct.pack(">HHHHHH", txid, flags, qd, an, 0, 0)


# ---------- build_query ----------

def test_build_query_single_ptr_layout():
    q = mdns.build_query()
    assert q == (hdr(1, 0, txid=0, flags=0) + enc("_ipps._tcp.local.")
                 + struct.pack(">HH", 12, 1))       # QTYPE PTR, QCLASS IN
    assert len(q) < 64                                # one small datagram


def test_build_query_two_questions_one_packet():
    q = mdns.build_query(("_ipps._tcp.local.", "_ipp._tcp.local."))
    assert struct.unpack(">6H", q[:12])[2] == 2     # QDCOUNT
    assert q[12:] == (enc("_ipps._tcp.local.") + struct.pack(">HH", 12, 1)
                      + enc("_ipp._tcp.local.") + struct.pack(">HH", 12, 1))


def test_build_query_txid_and_custom_name():
    q = mdns.build_query("_ipp._tcp.local.", txid=0xBEEF)
    assert q[:2] == b"\xbe\xef"
    assert enc("_ipp._tcp.local.") in q
    assert b"_ipps" not in q


# ---------- hand-built response fixtures ----------

def _resp_full(tls_txt=None, rp=None, a=True, aaaa=False,
               svc="_ipps._tcp.local."):
    """Browse reply: PTR -> SRV -> A/AAAA (+ TXT), all compressed.

    Question at 12: svc (ptr 12 = 0xC00C).
    Answers: PTR to instance (instance name written once, ptr'd after),
    SRV to epson-2850.local. port 631, A 192.168.68.64, AAAA optional,
    TXT optional with ipp_tls/rp keys.
    """
    m = hdr(1, 2 + bool(a) + bool(aaaa) + bool(tls_txt or rp)) \
        + enc(svc) + struct.pack(">HH", 12, 1)
    inst = b"\x0dEPSON ET-2850" + ptr(12)
    a1 = rr(ptr(12), mdns.QTYPE_PTR, inst)
    inst_off = len(m) + 2 + 10                      # where inst starts in m
    host = enc("epson-2850.local.")
    srv = struct.pack(">HHH", 0, 0, 631) + host
    a2 = rr(ptr(inst_off), mdns.QTYPE_SRV, srv)
    host_off = len(m) + len(a1) + 2 + 10 + 6        # target offset in m
    m += a1 + a2
    out = [m]
    if a:
        out.append(rr(ptr(host_off), mdns.QTYPE_A, bytes([192, 168, 68, 64])))
    if aaaa:
        out.append(rr(ptr(host_off), mdns.QTYPE_AAAA,
                      socket.inet_pton(socket.AF_INET6, "fe80::42")))
    if tls_txt or rp:
        txt = b""
        if tls_txt is not None:
            txt += (b"\x07ipp_tls" if tls_txt is True
                    else bytes([len(tls_txt) + 8]) + b"ipp_tls=" + tls_txt.encode())
        if rp:
            txt += bytes([len(rp) + 3]) + b"rp=" + rp.encode()
        out.append(rr(ptr(inst_off), mdns.QTYPE_TXT, txt))
    return b"".join(out)


def test_parse_ptr_srv_a_with_compression():
    recs = mdns.parse_messages(_resp_full())
    by = {}
    for r in recs:
        by.setdefault(r["type"], []).append(r)
    assert by["PTR"][0]["name"] == "_ipps._tcp.local."
    assert by["PTR"][0]["target"] == "EPSON ET-2850._ipps._tcp.local."
    assert by["SRV"][0]["target"] == "epson-2850.local."
    assert by["SRV"][0]["port"] == 631
    assert by["A"][0]["addr"] == "192.168.68.64"
    assert len(recs) == 3


def test_srv_target_via_compression_and_case():
    # SRV target is a 0xC0 pointer; matching must be case-insensitive.
    recs = mdns.parse_messages(_resp_full())
    srv = [r for r in recs if r["type"] == "SRV"][0]
    assert srv["target"].lower() == "epson-2850.local."
    got = mdns.resolve(recs)
    assert got == [("EPSON ET-2850._ipps._tcp.local.", "192.168.68.64",
                    631, True, "/ipp/print")]


def test_parse_multi_message_buffer():
    two = _resp_full() + _resp_full() + b"\x00" * 3     # trailing junk
    assert len(mdns.parse_messages(two)) == 6            # framed split works
    assert len(mdns.parse_messages([_resp_full(), _resp_full()])) == 6


def test_parse_truncation_tolerated():
    full = _resp_full()
    for cut in (0, 5, 12, 20, len(full) // 2, len(full) - 1):
        mdns.parse_messages(full[:cut])                  # must not raise
    assert mdns.parse_messages(b"garbage") == []
    assert mdns.parse_messages(full[:40]) == []          # cut inside 1st record
    assert len(mdns.parse_messages(full[:-1])) == 2      # last record cut,
    assert len(mdns.parse_messages(full)) == 3           # earlier ones kept


def test_parse_txt_ipp_tls_and_rp():
    props = mdns.parse_messages(_resp_full(tls_txt="false"))
    txt = [r for r in props if r["type"] == "TXT"][0]["props"]
    assert txt["ipp_tls"] == "false"
    got = mdns.resolve(props)
    assert got[0][3] is False                            # TXT beats service
    got = mdns.resolve(mdns.parse_messages(_resp_full(tls_txt=True)))
    assert got[0][3] is True                             # bare ipp_tls = true
    got = mdns.resolve(mdns.parse_messages(_resp_full(rp="print")))
    assert got[0][4] == "/print"                         # rp -> path, / added


def test_resolve_aaaa_fallback_and_pref_ipv4():
    only6 = mdns.parse_messages(_resp_full(a=False, aaaa=True))
    assert mdns.resolve(only6)[0][1] == "fe80::42"
    both = mdns.parse_messages(_resp_full(aaaa=True))
    assert mdns.resolve(both)[0][1] == "192.168.68.64"   # A preferred


def test_resolve_dedupes_identical_answers():
    recs = mdns.parse_messages(_resp_full() + _resp_full())
    assert len(mdns.resolve(recs)) == 1


# ---------- browse() flow with an injected fake socket ----------

class FakeSock:
    """Answers from a canned datagram list, then socket.timeout forever."""

    def __init__(self, datagrams):
        self.pending = list(datagrams)
        self.sent = []
        self.closed = False

    def sendto(self, data, addr):
        self.sent.append((data, addr))

    def settimeout(self, t):
        pass

    def recvfrom(self, n):
        if self.pending:
            return self.pending.pop(0), ("192.168.68.64", 5353)
        raise socket.timeout

    def close(self):
        self.closed = True


class Clock:
    """Monotonic that jumps 1 s per call — the browse loop must not use
    real time when a fake socket + clock are injected."""

    def __init__(self):
        self.t = 0.0

    def __call__(self):
        self.t += 1.0
        return self.t


def test_browse_flow_canned_responses_to_printer_list():
    sock = FakeSock([_resp_full(tls_txt="true", rp="ipp/print")])
    got = mdns.browse(timeout=2.0, sock=sock, clock=Clock())
    assert got == [("EPSON ET-2850._ipps._tcp.local.", "192.168.68.64",
                    631, True, "/ipp/print")]
    data, addr = sock.sent[0]
    assert addr == ("224.0.0.251", 5353)
    assert struct.unpack(">6H", data[:12])[2] == 2       # both service types
    assert b"_ipps" in data and b"_ipp" in data
    assert not sock.closed                               # caller owns it


def test_browse_ipp_service_type_gives_plain_hint():
    # same chain answered on _ipp._tcp, no TXT -> tls False from the type
    got = mdns.browse(timeout=2.0, sock=FakeSock([_resp_full(svc="_ipp._tcp.local.")]),
                      clock=Clock())
    assert got == [("EPSON ET-2850._ipp._tcp.local.", "192.168.68.64",
                    631, False, "/ipp/print")]


def test_browse_deadline_and_empty_streams():
    empty = FakeSock([])
    assert mdns.browse(timeout=2.0, sock=empty, clock=Clock()) == []

    class Repeater(FakeSock):              # one datagram repeated forever
        def recvfrom(self, n):
            return _resp_full(), ("192.168.68.64", 5353)

    got = mdns.browse(timeout=2.0, sock=Repeater([]), clock=Clock())
    assert len(got) == 1                   # deduped; clock ended the loop


def test_browse_socket_error_is_no_printers(monkeypatch):
    def boom():
        raise OSError("no multicast route")
    monkeypatch.setattr(mdns, "_mcast_socket", boom)
    assert mdns.browse(timeout=0.1) == []  # real path, error swallowed


# ---------- CLI wiring (offline) ----------

def test_discover_parser_defaults():
    import ippcli
    args = ippcli.build_parser().parse_args(["discover"])
    assert args.cmd == "discover" and args.timeout == 2.0
    assert ippcli.build_parser().parse_args(["discover", "--timeout", "0.5"]).timeout == 0.5


def test_short_instance():
    import ippcli
    assert ippcli._short_instance("EPSON ET-2850._ipps._tcp.local.") == "EPSON ET-2850"
    assert ippcli._short_instance("x._ipp._tcp.local.") == "x"
    assert ippcli._short_instance("no.suffix") == "no.suffix"


def test_cmd_discover_output_and_zero(monkeypatch, capsys):
    import ippcli

    class A:
        timeout = 2.0

    monkeypatch.setattr(ippcli.mdns, "browse",
                        lambda timeout: [("ET-2850._ipps._tcp.local.",
                                          "192.168.68.64", 631, True, "/ipp/print"),
                                         ("Old._ipp._tcp.local.",
                                          "192.168.68.10", 631, False, "/ipp/print")])
    ippcli.cmd_discover(A())
    out = capsys.readouterr().out.splitlines()
    assert out[0].split() == ["ET-2850", "ipps://192.168.68.64:631/ipp/print",
                              "(via", "ipps)"]
    assert out[1].split() == ["Old", "ipp://192.168.68.10:631/ipp/print",
                              "(via", "ipp)"]

    monkeypatch.setattr(ippcli.mdns, "browse", lambda timeout: [])
    try:
        ippcli.cmd_discover(A())
        assert False, "expected SystemExit"
    except SystemExit as e:                # sys.exit(msg): msg carries the hint,
        assert "no printers found" in str(e.code)   # interpreter exits 1
        assert "--via" in str(e.code)
