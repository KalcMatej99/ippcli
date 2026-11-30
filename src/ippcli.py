#!/usr/bin/env python3
"""ippcli — generic command-line IPP printing (stdlib + ghostscript only).

Works with any IPP/IPPS printer reachable over the network. Speaks IPP
(binary over HTTP POST, TLS optional) directly — no CUPS needed.

Examples:
  ippcli --host 192.168.68.64 status
  ippcli --via kalc-opicina --host 192.168.68.64 print doc.pdf --pages 1-3
  ippcli --uri ipps://printer.local:631/ipp/print print a.pdf b.pwg

Printer reachability:
  --host/--port/--path   build the URI from parts (default path /ipp/print;
                         ipps:// when --tls, which is implied unless --plain)
  --uri                  full ipp:// or ipps:// URI
  --via user@sshhost     open an SSH local-forward to the printer and connect
                         through it (for printers that reject our IP)

Commands:
  status                 printer state, queue, consumables, capabilities
  print FILES...         send jobs; PDF is converted to the best format the
                         printer advertises (native PDF, PWG raster or JPEG);
                         .pwg/.jpg/.jpeg are sent as-is. Pages are sent one
                         job at a time (small printers choke on parallel
                         bursts) and each is waited on unless --no-wait.
  --pages SPEC           per file, e.g. 1,3,5-8 (default: all)

Quirks handled (learned from an Epson ET-2850): explicit IPP begin-group tag,
document-format as mimeMediaType tag 0x49, status codes < 0x0100 are success,
multi-page jobs avoided, and Ghostscript's PWG-raster header bug for
page>1 inputs (every page is split to a single-page PDF before rastering).
"""
import argparse, atexit, os, socket, ssl, struct, subprocess, sys, tempfile, time
import urllib.parse

T_INT, T_ENUM, T_BOOL = 0x21, 0x23, 0x22
T_NAME, T_KEYWORD, T_URI, T_TEXT = 0x42, 0x44, 0x45, 0x41
T_CHARSET, T_LANG, T_MIME = 0x47, 0x48, 0x49
OP_PRINT, OP_JOB_ATTRS, OP_PRN_ATTRS = 0x0002, 0x0009, 0x000B
STATE = {3: "idle", 4: "processing", 5: "processing", 6: "stopped"}
JSTATE = {3: "pending", 4: "pending-held", 5: "processing", 6: "processing-stopped",
          7: "canceled", 8: "aborted", 9: "completed"}

_seq = [0]


def _attr(tag, name, *values):
    out = b""
    for i, v in enumerate(values):
        nm = name if i == 0 else ""
        b = struct.pack(">BH", tag, len(nm)) + nm.encode()
        if tag in (T_INT, T_ENUM):
            b += struct.pack(">H", 4) + struct.pack(">i", v)
        elif tag == T_BOOL:
            b += struct.pack(">H", 1) + bytes([1 if v else 0])
        else:
            vb = v.encode()
            b += struct.pack(">H", len(vb)) + vb
        out += b
    return out


def _request(op, attrs, data=b""):
    _seq[0] += 1
    return (bytes([2, 0, op >> 8, op & 0xFF]) + struct.pack(">i", _seq[0])
            + b"\x01" + b"".join(attrs) + b"\x03" + data)


def _decode(tag, raw):
    if tag in (T_INT, T_ENUM) and len(raw) == 4:
        return struct.unpack(">i", raw)[0]
    if tag == T_BOOL and len(raw) == 1:
        return raw[0] == 1
    return raw.decode("utf-8", errors="replace")


def _dechunk(body):
    out = bytearray()
    i = 0
    while i < len(body):
        j = body.find(b"\r\n", i)
        if j < 0:
            break
        try:
            n = int(body[i:j].split(b";")[0], 16)
        except ValueError:
            break
        if n == 0:
            break
        out += body[j + 2:j + 2 + n]
        i = j + 2 + n + 2
    return bytes(out)


def _parse(resp):
    if len(resp) < 8:
        return 0xFFFF, {}
    # IPP response layout: version(2) status-code(2) request-id(4) then groups
    code = struct.unpack(">H", resp[2:4])[0]
    i, attrs, last = 8, {}, None
    while i + 5 <= len(resp):
        tag = resp[i]; i += 1
        if tag <= 0x0F:
            continue
        nlen = struct.unpack(">H", resp[i:i+2])[0]; i += 2
        if i + nlen + 2 > len(resp):
            break
        name = resp[i:i+nlen].decode("utf-8", errors="replace"); i += nlen
        vlen = struct.unpack(">H", resp[i:i+2])[0]; i += 2
        if i + vlen > len(resp):
            break
        val = _decode(tag, resp[i:i+vlen]); i += vlen
        key = name if name else last
        if key is None:
            continue
        last = key
        attrs.setdefault(key, []).append(val)
    return code, attrs


class Printer:
    def __init__(self, uri, tunnel=None):
        self.uri = uri
        u = urllib.parse.urlparse(uri)
        self.tls = u.scheme == "ipps"
        self.host, self.port = u.hostname, u.port or 631
        self.path = u.path or "/ipp/print"
        self.tunnel = tunnel

    def _connect(self):
        host, port = (self.host, self.port)
        if self.tunnel:
            host, port = "127.0.0.1", self.tunnel
        s = socket.create_connection((host, port), timeout=90)
        if self.tls:
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            s = ctx.wrap_socket(s, server_hostname=self.host)
        return s

    def call(self, op, attrs, data=b""):
        payload = _request(op, attrs, data)
        s = self._connect()
        s.sendall(b"POST " + self.path.encode() + b" HTTP/1.1\r\nHost: " + self.host.encode()
                  + b"\r\nContent-Type: application/ipp\r\nContent-Length: %d"
                  b"\r\nConnection: close\r\n\r\n" % len(payload) + payload)
        buf = b""
        while True:
            try:
                c = s.recv(65536)
            except ssl.SSLError:
                break
            if not c:
                break
            buf += c
        s.close()
        i = buf.find(b"\r\n\r\n")
        if i < 0:
            return 0xFFFF, {}
        headers, body = buf[:i], buf[i + 4:]
        if os.environ.get("IPPCLI_DEBUG"):
            sys.stderr.write("RESP HEADERS:\n%s\nBODY[:64]: %s\n" % (headers.decode(errors="replace"), body[:64].hex()))
        if b"transfer-encoding: chunked" in headers.lower():
            body = _dechunk(body)
        else:
            for line in headers.split(b"\r\n"):
                if line.lower().startswith(b"content-length:"):
                    want = int(line.split(b":")[1])
                    body = body[:want]
                    break
        return _parse(body)

    def base_attrs(self):
        return [_attr(T_CHARSET, "attributes-charset", "utf-8"),
                _attr(T_LANG, "attributes-natural-language", "en-us"),
                _attr(T_URI, "printer-uri", self.uri)]

    def printer_attrs(self, requested=None):
        if requested is None:
            requested = ["printer-info", "printer-state", "printer-state-message",
                         "printer-state-reasons", "printer-is-accepting-jobs", "queued-job-count",
                         "document-format-supported", "media-default", "media-ready",
                         "marker-names", "marker-levels", "marker-colors", "marker-types"]
        a = self.base_attrs() + [_attr(T_KEYWORD, "requested-attributes", *requested)]
        return self.call(OP_PRN_ATTRS, a)

    def job_attrs(self, jid):
        return self.call(OP_JOB_ATTRS, self.base_attrs()
                         + [_attr(T_INT, "job-id", jid),
                            _attr(T_KEYWORD, "requested-attributes",
                                  "job-state", "job-state-reasons", "job-name")])

    def send(self, data, doc_format, name, extra=None):
        a = self.base_attrs() + [_attr(T_NAME, "requesting-user-name",
                                       os.environ.get("USER", "ippcli")),
                                 _attr(T_NAME, "job-name", name),
                                 _attr(T_MIME, "document-format", doc_format)]
        if extra:
            a += extra
        code, attrs = self.call(OP_PRINT, a, data)
        if code >= 0x0100:
            return None, "server-error-0x%04x %s" % (code, attrs.get("printer-status-message",
                               attrs.get("status-message", [""])))
        jid = (attrs.get("job-id") or [None])[0]
        # some firmwares answer successful-ok without a job-id once their
        # internal job store is full: accepted, but not trackable.
        return (jid if jid is not None else "-"), None

    def wait(self, jid, timeout):
        t0 = time.time()
        last = None
        while time.time() - t0 < timeout:
            time.sleep(3)
            code, a = self.job_attrs(jid)
            st = (a.get("job-state") or [None])[0]
            last = a
            if st is not None and st >= 7:
                return st, a.get("job-state-reasons", [])
        return None, (last or {}).get("job-state-reasons", ["timeout"])


def open_printer(args):
    if args.uri:
        uri = args.uri
    else:
        if not args.host:
            sys.exit("give --host or --uri")
        scheme = "ipp" if args.plain else "ipps"
        uri = "%s://%s:%d%s" % (scheme, args.host, args.port, args.path)
    tunnel = None
    if args.via:
        u = urllib.parse.urlparse(uri)
        phost, pport = u.hostname, u.port or 631
        local = socket.socket(); local.bind(("127.0.0.1", 0)); lport = local.getsockname()[1]; local.close()
        p = subprocess.Popen(["ssh", "-o", "BatchMode=yes", "-o", "ExitOnForwardFailure=yes",
                              "-N", "-L", "127.0.0.1:%d:%s:%d" % (lport, phost, pport), args.via],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        atexit.register(p.terminate)
        for _ in range(25):
            try:
                socket.create_connection(("127.0.0.1", lport), timeout=1).close()
                break
            except OSError:
                time.sleep(0.2)
        else:
            p.terminate(); sys.exit("ssh tunnel to printer failed to open via %s" % args.via)
        tunnel = lport
    return Printer(uri, tunnel)


def pages_from_spec(spec, n):
    if not spec:
        return list(range(1, n + 1))
    out = set()
    for part in spec.split(","):
        if "-" in part:
            a, b = part.split("-", 1)
            out.update(range(int(a or 1), int(b or n) + 1))
        else:
            out.add(int(part))
    return sorted(p for p in out if 1 <= p <= n)


def _gs(cmd):
    r = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    if r.returncode != 0:
        raise RuntimeError("ghostscript failed: %s" % r.stderr.decode(errors="replace")[-400:])


def split_page_pdf(pdf, page):
    """Single-page PDF via gs pdfwrite (pdfwrite is immune to the pwgraster
    FirstPage header bug, and gives every page a clean page-1 context)."""
    fd, out = tempfile.mkstemp(suffix=".pdf"); os.close(fd)
    _gs(["gs", "-q", "-dBATCH", "-dNOPAUSE", "-dSAFER", "-sDEVICE=pdfwrite",
         "-dFirstPage=%d" % page, "-dLastPage=%d" % page, "-sOutputFile=" + out, pdf])
    return out


def to_pwg(single_pdf, dpi):
    fd, out = tempfile.mkstemp(suffix=".pwg"); os.close(fd)
    _gs(["gs", "-q", "-dBATCH", "-dNOPAUSE", "-dSAFER", "-sDEVICE=pwgraster",
         "-r%d" % dpi, "-sOutputFile=" + out, single_pdf])
    with open(out, "rb") as f:
        magic = f.read(11)
    if magic != b"RaS2PwgRast":
        os.unlink(out)
        raise RuntimeError("raster for %s lacks PWG magic (%r)" % (single_pdf, magic))
    return out


def to_jpeg(single_pdf, dpi):
    fd, out = tempfile.mkstemp(suffix=".jpg"); os.close(fd)
    _gs(["gs", "-q", "-dBATCH", "-dNOPAUSE", "-dSAFER", "-sDEVICE=jpeg",
         "-r%d" % dpi, "-dJPEGQ=90", "-sOutputFile=" + out, single_pdf])
    return out


def pick_format(supported, want=None):
    if not supported:
        supported = ["application/pdf", "image/pwg-raster", "image/jpeg"]
    order = ["application/pdf", "image/pwg-raster", "image/jpeg", "application/octet-stream"]
    if want:
        order = [want] + order
    for f in order:
        if f in supported:
            return "image/pwg-raster" if f == "application/octet-stream" else f
    return None


def cmd_status(prn, args):
    code, a = prn.printer_attrs()
    if code >= 0x0100:
        sys.exit("printer error 0x%04x" % code)
    print("uri:              ", prn.uri)
    print("state:            ", STATE.get((a.get("printer-state") or [0])[0], a.get("printer-state")),
          a.get("printer-state-reasons", []))
    print("accepting jobs:   ", a.get("printer-is-accepting-jobs"))
    print("queued jobs:      ", a.get("queued-job-count"))
    print("info:             ", (a.get("printer-info") or [""])[0])
    print("formats:          ", a.get("document-format-supported"))
    print("media default:    ", (a.get("media-default") or [""])[0], "| ready:", a.get("media-ready"))
    names, levels, colors, types = (a.get("marker-names", []), a.get("marker-levels", []),
                                    a.get("marker-colors", []), a.get("marker-types", []))
    for n, l, c, t in zip(names, levels, colors + [""] * 9, types + [""] * 9):
        print("marker:            %s (%s %s) %s%%" % (n, c, t, l))


def cmd_print(prn, args):
    code, a = prn.printer_attrs(["document-format-supported", "printer-state", "printer-state-reasons"])
    if code >= 0x0100:
        sys.exit("printer error 0x%04x" % code)
    reasons = a.get("printer-state-reasons", [])
    if reasons and reasons != ["none"]:
        print("warning: printer-state-reasons: %s" % reasons, file=sys.stderr)
    fmt = pick_format(a.get("document-format-supported"), args.format)
    if not fmt:
        sys.exit("printer supports no format ippcli can produce: %s" % a.get("document-format-supported"))
    print("document-format:  ", fmt, file=sys.stderr)
    jobs, tmps = [], []
    for path in args.files:
        ext = os.path.splitext(path)[1].lower()
        if ext in (".pwg"):
            jobs.append((open(path, "rb").read(), fmt if fmt == "image/pwg-raster" else "image/pwg-raster",
                         os.path.basename(path)))
            continue
        if ext in (".jpg", ".jpeg"):
            jobs.append((open(path, "rb").read(), "image/jpeg", os.path.basename(path)))
            continue
        n = _pdf_pages(path)
        for p in pages_from_spec(args.pages, n):
            sp = split_page_pdf(path, p); tmps.append(sp)
            if fmt == "application/pdf":
                jobs.append((open(sp, "rb").read(), fmt, "%s p%d" % (os.path.basename(path), p)))
            elif fmt == "image/jpeg":
                jp = to_jpeg(sp, args.dpi); tmps.append(jp)
                jobs.append((open(jp, "rb").read(), fmt, "%s p%d" % (os.path.basename(path), p)))
            else:
                wp = to_pwg(sp, args.dpi); tmps.append(wp)
                jobs.append((open(wp, "rb").read(), fmt, "%s p%d" % (os.path.basename(path), p)))
    fails = 0
    for data, dfmt, name in jobs:
        jid, err = prn.send(data, dfmt, name)
        if err:
            print("FAIL %s: %s" % (name, err)); fails += 1; continue
        if jid == "-":
            print("SENT job=? %s (accepted, printer gives no job-id)" % name)
            time.sleep(5)
            continue
        if args.no_wait:
            print("SENT job=%s %s" % (jid, name)); continue
        st, reasons = prn.wait(jid, args.job_timeout)
        if st == 9:
            print("OK   job=%s %s" % (jid, name))
        else:
            fails += 1
            print("FAIL job=%s %s: state=%s reasons=%s" % (jid, name, JSTATE.get(st, st), reasons))
    for t in tmps:
        try:
            os.unlink(t)
        except OSError:
            pass
    print("done: %d jobs, %d failed" % (len(jobs), fails))
    sys.exit(1 if fails else 0)


def _pdf_pages(path):
    try:
        out = subprocess.run(["pdfinfo", path], capture_output=True, text=True).stdout
        for line in out.splitlines():
            if line.startswith("Pages:"):
                return int(line.split()[1])
    except FileNotFoundError:
        pass
    out = subprocess.run(["gs", "-q", "-dBATCH", "-dNOPAUSE", "-dSAFER", "-sDEVICE=nullpage", path],
                         capture_output=True, text=True)
    import re
    m = re.findall(r"Page[^\d]*(\d+)", out.stdout or "")
    if not m:
        raise RuntimeError("cannot count pages of %s (install pdfinfo)" % path)
    return int(m[-1])


def main():
    ap = argparse.ArgumentParser(prog="ippcli", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--uri"); ap.add_argument("--host"); ap.add_argument("--port", type=int, default=631)
    ap.add_argument("--path", default="/ipp/print")
    ap.add_argument("--plain", action="store_true", help="ipp:// without TLS")
    ap.add_argument("--via", metavar="user@sshhost", help="reach the printer through an SSH tunnel")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    p = sub.add_parser("print")
    p.add_argument("files", nargs="+")
    p.add_argument("--pages")
    p.add_argument("--format", help="force document-format (e.g. application/pdf, image/pwg-raster)")
    p.add_argument("--dpi", type=int, default=300)
    p.add_argument("--no-wait", action="store_true")
    p.add_argument("--job-timeout", type=int, default=180)
    args = ap.parse_args()
    prn = open_printer(args)
    if args.cmd == "status":
        cmd_status(prn, args)
    else:
        cmd_print(prn, args)


if __name__ == "__main__":
    main()
