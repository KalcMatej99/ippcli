#!/usr/bin/env python3
"""ippcli — generic command-line IPP printing (stdlib + ghostscript only).

Works with any IPP/IPPS printer reachable over the network. Speaks IPP
(binary over HTTP POST, TLS optional) directly — no CUPS needed.

Examples:
  ippcli epson status                # with a [printers.epson] alias configured
  ippcli --host 192.168.68.64 status
  ippcli --via kalc-opicina --host 192.168.68.64 print doc.pdf --pages 1-3
  ippcli epson print doc.pdf --sides two-sided-long-edge --gray --number-up 2
  ippcli --uri ipps://printer.local:631/ipp/print print a.pdf b.pwg

Printer aliases (~/.config/ippcli.toml, or --config PATH / $IPPCLI_CONFIG):
  default = "epson"
  [printers.epson]
  uri = "ipps://192.168.68.64:631/ipp/print"
  via = "kalc-opicina"        # optional: opens the SSH tunnel automatically
  dpi = 300                   # optional print defaults (flags still win)
  format = "image/pwg-raster" # optional
Manage them with `ippcli printers` (list) and `ippcli add NAME --uri ...`.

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
  printers               list configured aliases (config only, no network)
  add NAME --uri URI     append a printer alias to the config file
  discover               find IPP/IPPS printers on the LAN via raw mDNS
                         multicast (stdlib only; --timeout SECS, default 2)
  --pages SPEC           per file, e.g. 1,3,5-8 (default: all)
  job options            --sides/--color/--gray/--quality/--number-up/--copies
                         are sent as IPP attributes (sides, print-color-mode,
                         print-quality, number-up, copies) and checked
                         against the printer's advertised capabilities first.

Quirks handled (learned from an Epson ET-2850): explicit IPP begin-group tag,
document-format as mimeMediaType tag 0x49, status codes < 0x0100 are success,
multi-page jobs avoided unless the options need one (two-sided sides or
--number-up > 1 bundle the selected pages into ONE merged job), and
Ghostscript's PWG-raster header bug for page>1 inputs (every page is split
to a single-page PDF before rastering).
"""
import argparse, atexit, os, socket, ssl, struct, subprocess, sys, tempfile, time
import tomllib, urllib.parse

import mdns

T_INT, T_ENUM, T_BOOL = 0x21, 0x23, 0x22
T_NAME, T_KEYWORD, T_URI, T_TEXT = 0x42, 0x44, 0x45, 0x41
T_CHARSET, T_LANG, T_MIME = 0x47, 0x48, 0x49
OP_PRINT, OP_JOB_ATTRS, OP_PRN_ATTRS = 0x0002, 0x0009, 0x000B
STATE = {3: "idle", 4: "processing", 5: "processing", 6: "stopped"}
JSTATE = {3: "pending", 4: "pending-held", 5: "processing", 6: "processing-stopped",
          7: "canceled", 8: "aborted", 9: "completed"}


def job_outcome(state, timed_out, fetch_failed=False):
    """Classify a job-poll result for cmd_print reporting (pure).

    ok    -> completed (9)
    fail  -> canceled (7) / aborted (8), or repeated attribute-fetch errors
    pend  -> timeout while still queued/processing (3-6) or state unknown
             (a parse gap); a slow job is success-with-followup, not failure.
    """
    if fetch_failed:
        return "fail"
    if state == 9:
        return "ok"
    if state in (7, 8):
        return "fail"
    return "pend"

CMDS = ("status", "print", "printers", "add", "discover")
_VALUE_FLAGS = ("--uri", "--host", "--port", "--path", "--via", "--config", "--printer")

# print job options (P3): flag/config vocabularies -> IPP attribute values
SIDES = ("simplex", "two-sided-long-edge", "two-sided-short-edge")
# CLI word -> IPP sides keyword. 'simplex' is CUPS vocabulary; IPP says
# 'one-sided', and firmwares advertise the IPP word (ET-2850 probe:
# sides-supported = one-sided, two-sided-short-edge, two-sided-long-edge),
# so sending the raw CLI word would gate out a legal request.
SIDES_WIRE = {"simplex": "one-sided"}
COLOR_MODES = ("color", "gray", "mono")
# internal vocab -> IPP print-color-mode value sent on the wire. 'gray' is
# NOT an IPP value (ET-2850 probe: supported = color, monochrome,
# auto-monochrome, process-monochrome, auto), so --gray maps to
# process-monochrome (printer-side forced gray conversion) and config
# color="mono" maps to monochrome.
COLOR_MODE = {"color": "color", "gray": "process-monochrome", "mono": "monochrome"}
QUALITY = {"draft": 3, "normal": 4, "high": 5}   # print-quality enum values


# ---------- printer alias config (~/.config/ippcli.toml, tomllib) ----------

def default_config_path():
    """$XDG_CONFIG_HOME/ippcli.toml, else ~/.config/ippcli.toml."""
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(base, "ippcli.toml")


def config_path(cli_path=None):
    """Effective config path: --config flag > $IPPCLI_CONFIG > XDG default."""
    return cli_path or os.environ.get("IPPCLI_CONFIG") or default_config_path()


def load_config(path):
    """Parse the TOML config; {} when the file does not exist.

    Malformed TOML or unreadable file -> clean error naming the path.
    """
    try:
        with open(path, "rb") as f:
            return tomllib.load(f)
    except FileNotFoundError:
        return {}
    except tomllib.TOMLDecodeError as e:
        sys.exit("invalid config %s: %s" % (path, e))
    except OSError as e:
        sys.exit("cannot read config %s: %s" % (path, e))


def config_printers(cfg):
    p = (cfg or {}).get("printers")
    return p if isinstance(p, dict) else {}


def _patch_uri(uri, port=None, path=None):
    """Override port/path of an alias URI (no userinfo, no IPv6 brackets)."""
    if not uri or not (port or path):
        return uri
    u = urllib.parse.urlsplit(uri)
    port = port or u.port or (443 if u.scheme == "ipps" else 631)
    u = u._replace(netloc="%s:%d" % (u.hostname or "", port),
                   path=path or u.path or "/ipp/print")
    return u.geturl()


class Target:
    """Resolved per-invocation printer: connection (uri, via) + job defaults."""

    def __init__(self, uri=None, via=None, dpi=None, format=None, sides=None,
                 color_mode=None, quality=None, number_up=None, copies=None):
        self.uri, self.via, self.dpi, self.format = uri, via, dpi, format
        self.sides, self.color_mode, self.quality = sides, color_mode, quality
        self.number_up, self.copies = number_up, copies


def _alias_color(entry):
    """color_mode from an alias entry: `color = true`, or a mode string."""
    c = entry.get("color")
    if c is True:
        return "color"
    if isinstance(c, str) and c in COLOR_MODES:
        return c
    return None


def resolve_target(args, config):
    """Resolve the printer target for one invocation. Pure: no files, no net.

    Precedence: explicit CLI flag > alias entry > top-level config default
    (for dpi/format). Job options (sides/color/quality/number-up/copies)
    follow flag > alias > none. Printer selection: args.printer (--printer
    flag or a bare leading positional), else the config's top-level
    `default` when no --host/--uri was given, else plain v1 flag behavior.
    """
    printers = config_printers(config)
    name = getattr(args, "printer", None)
    if name is None and not (args.host or args.uri):
        name = config.get("default")
    entry = {}
    if name is not None:
        if name not in printers:
            if printers:
                sys.exit("unknown printer '%s' (known: %s)"
                         % (name, ", ".join(sorted(printers))))
            sys.exit("unknown printer '%s' (no printers configured; "
                     "use --host/--uri or `ippcli add`)" % name)
        e = printers[name]
        entry = e if isinstance(e, dict) else {}
    uri = args.uri
    if not uri and args.host:
        scheme = "ipp" if args.plain else "ipps"
        uri = "%s://%s:%d%s" % (scheme, args.host, args.port, args.path)
    if not uri:
        uri = _patch_uri(entry.get("uri"), entry.get("port"), entry.get("path"))
    if not uri:
        sys.exit("give --host or --uri" if not name else
                 "printer '%s' has no uri (give --host/--uri or set uri in config)" % name)
    # job options: flag > alias entry > none (v1 host/uri usage sees no alias)
    return Target(uri,
                  args.via or entry.get("via"),
                  getattr(args, "dpi", None) or entry.get("dpi")
                      or config.get("dpi") or 300,
                  getattr(args, "format", None) or entry.get("format")
                      or config.get("format"),
                  sides=getattr(args, "sides", None) or entry.get("sides"),
                  color_mode=("color" if getattr(args, "color", False) else
                              "gray" if getattr(args, "gray", False) else
                              _alias_color(entry)),
                  quality=getattr(args, "quality", None) or entry.get("quality"),
                  number_up=getattr(args, "number_up", None) or entry.get("number-up"),
                  copies=getattr(args, "copies", None) or entry.get("copies"))


def scan_root(argv):
    """Pre-argparse scan: root-level flag values and index of the first
    positional token. Values of _VALUE_FLAGS are consumed with their flag.
    ippcli has no short flags; stops at the first bare token or `--`."""
    flags, i = {}, 0
    while i < len(argv):
        tok = argv[i]
        if tok == "--":
            break
        if tok.startswith("--"):
            name, eq, val = tok.partition("=")
            if not eq and name in _VALUE_FLAGS:
                if i + 1 < len(argv):
                    val = argv[i + 1]
                i += 2
            else:
                i += 1
            flags.setdefault(name, val)
            continue
        if tok.startswith("-") and tok != "-":
            i += 1
            continue
        break
    return flags, (i if i < len(argv) else None)


def pull_printer(argv, known):
    """Split a bare leading printer alias out of argv (before argparse).

    The first bare (non-flag, non-flag-value) token is taken as a printer
    name when it is not a command word and it is either a known alias or no
    --host/--uri is given — so v1 usage (`--host X status`,
    `--via h --host X print f.pdf`) and command words like `print` are
    never eaten. Returns (name|None, remaining_argv)."""
    flags, idx = scan_root(argv)
    if idx is None:
        return None, argv
    tok = argv[idx]
    if tok in CMDS:
        return None, argv
    if tok in known or not ({"--host", "--uri"} & set(flags)):
        return tok, argv[:idx] + argv[idx + 1:]
    return None, argv


def _toml_key(name):
    if name and all(c.isascii() and (c.isalnum() or c in "_-") for c in name):
        return name
    return '"%s"' % name.replace("\\", "\\\\").replace('"', '\\"')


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
        """Poll Get-Job-Attributes until the job reaches a terminal state
        (canceled 7 / aborted 8 / completed 9) or the timeout expires.

        Returns (state, reasons, outcome) where outcome is "ok" (completed),
        "fail" (canceled/aborted, or repeated Get-Job-Attributes errors) or
        "pend" (timeout while the job is still queued/processing, states
        3-6). A firmware that omits job-state on some polls is tolerated:
        those ticks are skipped and the last good state is kept, so a
        slow-but-healthy job reports "pend" rather than a bogus failure.
        """
        t0 = time.time()
        last_st, last_reasons = None, []
        fetch_fail = 0
        while time.time() - t0 < timeout:
            time.sleep(3)
            code, a = self.job_attrs(jid)
            if code >= 0x0100:                 # server error on this poll
                fetch_fail += 1
                if fetch_fail >= 3:            # repeated: job is untrackable
                    return (None, ["job-attribute-fetch-failed-0x%04x" % code],
                            job_outcome(None, True, fetch_failed=True))
                continue
            fetch_fail = 0
            st = (a.get("job-state") or [None])[0]
            last_st = st                       # None on parse gaps: keep polling
            last_reasons = a.get("job-state-reasons", [])
            if st is not None and st >= 7:     # terminal canceled/aborted/completed
                return st, last_reasons, job_outcome(st, False)
        # timeout: the job may still be queued/processing — not a failure.
        return last_st, (last_reasons or ["timeout"]), job_outcome(last_st, True)


def open_printer(target):
    uri, via = target.uri, target.via
    tunnel = None
    if via:
        u = urllib.parse.urlparse(uri)
        phost, pport = u.hostname, u.port or 631
        local = socket.socket(); local.bind(("127.0.0.1", 0)); lport = local.getsockname()[1]; local.close()
        p = subprocess.Popen(["ssh", "-o", "BatchMode=yes", "-o", "ExitOnForwardFailure=yes",
                              "-N", "-L", "127.0.0.1:%d:%s:%d" % (lport, phost, pport), via],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        atexit.register(p.terminate)
        for _ in range(25):
            try:
                socket.create_connection(("127.0.0.1", lport), timeout=1).close()
                break
            except OSError:
                time.sleep(0.2)
        else:
            p.terminate(); sys.exit("ssh tunnel to printer failed to open via %s" % via)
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


def merge_pages_pdf(pdf, pages):
    """Selected pages of `pdf` as ONE file: split_page_pdf each (clean
    page-1 contexts), then a single gs pdfwrite invocation concatenates
    them (pdfwrite is immune to the pwgraster FirstPage header bug).
    Intermediate single-page files are removed; returns a temp path."""
    singles = [split_page_pdf(pdf, p) for p in pages]
    fd, out = tempfile.mkstemp(suffix=".pdf"); os.close(fd)
    try:
        _gs(["gs", "-q", "-dBATCH", "-dNOPAUSE", "-dSAFER", "-sDEVICE=pdfwrite",
             "-sOutputFile=" + out] + singles)
    finally:
        for s in singles:
            try:
                os.unlink(s)
            except OSError:
                pass
    return out


def to_pwg(single_pdf, dpi):
    fd, out = tempfile.mkstemp(suffix=".pwg"); os.close(fd)
    # Firmware trap #8: many printers (e.g. Epson ET-2850) advertise
    # pwg-raster-document-type-supported=[sgray_8, srgb_8] only, but gs's
    # pwgraster device defaults to 1-bit Black raster -> everything prints
    # in black ink regardless of print-color-mode. Force srgb_8 (ColorSpace
    # 19 = CUPS_CSPACE_SRGB, 8 bits/color); gs >=10 with libcups >=2.4
    # honors these cups device params and emits spec-conformant 5102.4.
    _gs(["gs", "-q", "-dBATCH", "-dNOPAUSE", "-dSAFER", "-sDEVICE=pwgraster",
         "-dcupsColorSpace=19", "-dcupsBitsPerColor=8",
         "-r%d" % dpi, "-sOutputFile=" + out, single_pdf])
    with open(out, "rb") as f:
        magic = f.read(11)
    if magic != b"RaS2PwgRast":
        os.unlink(out)
        raise RuntimeError("raster for %s lacks PWG magic (%r)" % (single_pdf, magic))
    return out


PWG_PAGE_HDR = 1796  # PWG 5102.4 Table 1 page-header size
_DUPLEX_LONG, _DUPLEX_SHORT = 1, 0


def pwg_mark_duplex(data, long_edge=True):
    """Firmware trap #11: raster-only firmwares (Epson ET-2850 confirmed:
    job 3 carried sides=two-sided-long-edge, answered successful-ok, printed
    two simplex sheets) IGNORE the IPP `sides` attribute for raster jobs and
    key duplex off the per-page raster header — gs always writes
    Duplex=0/LeadingEdge=0 there. PWG 5102.4 Table 1: Duplex int32 BE at
    header offset 272, LeadingEdge at 308 (0=ShortEdgeFirst, 1=LongEdgeFirst).
    Patch every page header; locate via the "PwgRaster\\0" CString at offset 0
    of each header (first sits right after the 4-byte RaS2 sync) validated by
    sane Width/Height/BitsPerPixel/ColorOrder before touching anything.
    Returns (patched bytes, pages_patched)."""
    out = bytearray(data)
    pos, n = 0, 0
    while True:
        h = out.find(b"PwgRaster\x00", pos)
        if h < 0 or h + PWG_PAGE_HDR > len(out):
            break
        w, hgt = struct.unpack_from(">ii", out, h + 372)   # Width, Height
        bpp, = struct.unpack_from(">i", out, h + 388)      # BitsPerPixel
        co, = struct.unpack_from(">i", out, h + 396)       # ColorOrder
        if 0 < w < 100000 and 0 < hgt < 100000 and bpp in (1, 8, 24, 32) and co == 0:
            struct.pack_into(">i", out, h + 272, 1)  # Duplex
            struct.pack_into(">i", out, h + 308,
                             _DUPLEX_LONG if long_edge else _DUPLEX_SHORT)
            n += 1
            pos = h + PWG_PAGE_HDR
        else:
            pos = h + 1  # false hit inside compressed rows; keep scanning
    return bytes(out), n


def raster_for_send(data, sides):
    """Raster bytes as they must go on the wire for `sides`: two-sided
    requests additionally get the trap-#11 header patch. Returns
    (bytes, pages_patched); non-duplex sides is a passthrough."""
    if sides == "two-sided-long-edge":
        return pwg_mark_duplex(data, True)
    if sides == "two-sided-short-edge":
        return pwg_mark_duplex(data, False)
    return data, 0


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


# ---------- print job options -> IPP job attributes (capability-gated) -----

def _opt(opts, key):
    return opts.get(key) if isinstance(opts, dict) else getattr(opts, key, None)


def _is_range_str(v):
    """A rangeOfInteger as _parse surfaces it: 8 raw bytes decoded as text."""
    return isinstance(v, str) and len(v) == 8 and all(ord(c) < 0x20 for c in v)


def _cap_allows(values, want):
    """Membership in a *-supported capability list. Accepts exact matches
    (ints; numeric strings too), IPP rangeOfInteger records as they come
    out of _parse, and plain 'lo-hi' text — firmwares vary."""
    for v in values:
        if v == want:
            return True
        if _is_range_str(v):
            lo, hi = struct.unpack(">ii", v.encode("latin-1"))
            if lo <= want <= hi:
                return True
        elif isinstance(v, str):
            lo, sep, hi = v.partition("-")
            try:
                if sep and int(lo) <= want <= int(hi):
                    return True
            except ValueError:
                pass
    return False


def _fmt_caps(values):
    """Render a capability list for an error message (ranges as 'lo-hi')."""
    out = []
    for v in values:
        if _is_range_str(v):
            lo, hi = struct.unpack(">ii", v.encode("latin-1"))
            out.append("%d-%d" % (lo, hi))
        else:
            out.append(str(v))
    return ", ".join(out)


def build_job_options(args_or_opts, caps):
    """Map print options to IPP job attributes, gated by printer caps.

    args_or_opts: dict or namespace with sides / color / quality /
    number_up / copies (color already resolved to a COLOR_MODES value;
    resolve_target does flag>alias precedence). caps: the attributes dict
    from Get-Printer-Attributes. Returns (list of attribute bytes for
    Print-Job's extra=, list of error strings) — on any error the bytes
    list holds only attributes that passed, and callers must refuse the
    job rather than half-apply options. Color goes out as the IPP value
    from COLOR_MODE (--gray -> process-monochrome, mono -> monochrome),
    and capability gating checks that mapped value, not the flag word.

    Gating rule: a *supported capability attribute that is ABSENT from the
    response allows the option — small firmwares omit optional capability
    attributes they do support, so absence is unknown, not unsupported,
    and refusing there would break working printers. What the printer
    does list is enforced strictly, errors naming the supported values.
    """
    caps = caps or {}
    out, errs = [], []

    sides = _opt(args_or_opts, "sides")
    if sides:
        wire = SIDES_WIRE.get(sides, sides)
        sup = caps.get("sides-supported")
        if sup is not None and wire not in sup:
            errs.append("sides: %s not supported by this printer "
                        "(supported: %s)" % (wire, _fmt_caps(sup)))
        else:
            out.append(_attr(T_KEYWORD, "sides", wire))

    color = _opt(args_or_opts, "color")
    if color:
        if color not in COLOR_MODES:
            errs.append("color mode '%s' unknown (use color|gray|mono)" % color)
        else:
            # send the mapped IPP value (gray -> process-monochrome: 'gray'
            # is not an IPP print-color-mode value and would gate itself out)
            mode = COLOR_MODE[color]
            sup = caps.get("print-color-mode-supported")
            if sup is not None and mode not in sup:
                errs.append("print-color-mode: %s not supported by this printer "
                            "(supported: %s)" % (mode, _fmt_caps(sup)))
            else:
                out.append(_attr(T_KEYWORD, "print-color-mode", mode))

    quality = _opt(args_or_opts, "quality")
    if quality:
        q = QUALITY.get(quality) if isinstance(quality, str) else None
        if q is None:
            errs.append("quality '%s' unknown (use draft|normal|high)" % quality)
        else:
            sup = caps.get("print-quality-supported")
            if sup is not None and not _cap_allows(sup, q):
                errs.append("print-quality: %s not supported by this printer "
                            "(supported: %s)" % (quality, _fmt_caps(sup)))
            else:
                out.append(_attr(T_ENUM, "print-quality", q))

    nup = _opt(args_or_opts, "number_up")
    if nup:
        nup = int(nup)
        sup = caps.get("number-up-supported")
        if sup is not None and not _cap_allows(sup, nup):
            errs.append("number-up: %d not supported by this printer "
                        "(supported: %s)" % (nup, _fmt_caps(sup)))
        else:
            out.append(_attr(T_INT, "number-up", nup))

    copies = _opt(args_or_opts, "copies")
    if copies:
        out.append(_attr(T_INT, "copies", int(copies)))

    return out, errs


def needs_multi_page_job(opts):
    """True when the options only make sense if every selected page rides
    ONE job: duplex sides (per-page jobs would duplex single sheets) or
    number-up > 1 (else each sheet holds one page scaled N ways). Simplex
    with number-up 1 keeps the default per-page path. Pure; dict or
    namespace (via _opt)."""
    sides = _opt(opts, "sides")
    if sides in ("two-sided-long-edge", "two-sided-short-edge"):
        return True
    nup = _opt(opts, "number_up")
    return nup is not None and int(nup) > 1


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
    code, a = prn.printer_attrs(["document-format-supported", "printer-state",
                                 "printer-state-reasons", "sides-supported",
                                 "print-color-mode-supported",
                                 "number-up-supported", "print-quality-supported"])
    if code >= 0x0100:
        sys.exit("printer error 0x%04x" % code)
    reasons = a.get("printer-state-reasons", [])
    if reasons and reasons != ["none"]:
        print("warning: printer-state-reasons: %s" % reasons, file=sys.stderr)
    opts = dict(sides=args.sides, color=args.color_mode, quality=args.quality,
                number_up=args.number_up, copies=args.copies)
    extra, errs = build_job_options(opts, a)   # built once, used by every job
    if errs:
        sys.exit("unsupported print options: " + "; ".join(errs))
    given = {k: v for k, v in opts.items() if v}
    if given:
        print("job options:      ", given, file=sys.stderr)
    fmt = pick_format(a.get("document-format-supported"), args.format)
    if not fmt:
        sys.exit("printer supports no format ippcli can produce: %s" % a.get("document-format-supported"))
    print("document-format:  ", fmt, file=sys.stderr)
    jobs, tmps = [], []
    # duplex/number-up options are meaningless across separate single-page
    # jobs: bundle the selected pages of each file into one merged job
    # (jpeg has no multi-page form, so it stays per-page).
    bundle = needs_multi_page_job(opts) and fmt != "image/jpeg"
    for path in args.files:
        ext = os.path.splitext(path)[1].lower()
        if ext in (".pwg"):
            data, _ = raster_for_send(open(path, "rb").read(), args.sides)
            jobs.append((data, fmt if fmt == "image/pwg-raster" else "image/pwg-raster",
                         os.path.basename(path)))
            continue
        if ext in (".jpg", ".jpeg"):
            jobs.append((open(path, "rb").read(), "image/jpeg", os.path.basename(path)))
            continue
        sel = pages_from_spec(args.pages, _pdf_pages(path))
        if bundle and sel:
            mp = merge_pages_pdf(path, sel); tmps.append(mp)
            if sel[0] == sel[-1]:
                name = "%s p%d" % (os.path.basename(path), sel[0])
            else:
                name = "%s p%d-%d" % (os.path.basename(path), sel[0], sel[-1])
            if fmt == "application/pdf":
                jobs.append((open(mp, "rb").read(), fmt, name))
            else:
                wp = to_pwg(mp, args.dpi); tmps.append(wp)  # one pwgraster run on page 1 -> magic present
                data, _ = raster_for_send(open(wp, "rb").read(), args.sides)
                jobs.append((data, fmt, name))
            continue
        for p in sel:
            sp = split_page_pdf(path, p); tmps.append(sp)
            if fmt == "application/pdf":
                jobs.append((open(sp, "rb").read(), fmt, "%s p%d" % (os.path.basename(path), p)))
            elif fmt == "image/jpeg":
                jp = to_jpeg(sp, args.dpi); tmps.append(jp)
                jobs.append((open(jp, "rb").read(), fmt, "%s p%d" % (os.path.basename(path), p)))
            else:
                wp = to_pwg(sp, args.dpi); tmps.append(wp)
                data, _ = raster_for_send(open(wp, "rb").read(), args.sides)
                jobs.append((data, fmt, "%s p%d" % (os.path.basename(path), p)))
    fails = 0
    for data, dfmt, name in jobs:
        jid, err = prn.send(data, dfmt, name, extra=extra)
        if err:
            print("FAIL %s: %s" % (name, err)); fails += 1; continue
        if jid == "-":
            print("SENT job=? %s (accepted, printer gives no job-id)" % name)
            time.sleep(5)
            continue
        if args.no_wait:
            print("SENT job=%s %s" % (jid, name)); continue
        st, reasons, outcome = prn.wait(jid, args.job_timeout)
        if outcome == "ok":
            print("OK   job=%s %s" % (jid, name))
        elif outcome == "pend":
            # timeout while still queued/processing: accepted and printing
            # is success, surface it and let `ippcli status` follow it up.
            print("PEND job=%s %s: still %s after %ds "
                  "(use ippcli status / job %s to follow)"
                  % (jid, name, JSTATE.get(st, "unknown"), args.job_timeout, jid))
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


def cmd_printers(cfg, cfg_path):
    """List configured printers. Config only — never touches the network."""
    printers = config_printers(cfg)
    default = cfg.get("default")
    print("config:         ", cfg_path,
          "" if os.path.exists(cfg_path) else "(missing)")
    if not printers:
        print("no printers configured — add one: "
              "ippcli add NAME --uri ipps://host:631/ipp/print")
        return
    for name in sorted(printers):
        e = printers[name]
        e = e if isinstance(e, dict) else {}
        line = "%-14s %s" % (name, e.get("uri", "(no uri)"))
        if e.get("via"):
            line += "  via %s" % e["via"]
        if name == default:
            line += "  (default)"
        print(line)


def cmd_add(args, cfg, cfg_path):
    """Append a [printers.NAME] section as canonical TOML text.

    Creates file and parent dirs; never rewrites existing content;
    duplicate name is a clean error."""
    if args.name in config_printers(cfg):
        sys.exit("printer '%s' is already configured in %s" % (args.name, cfg_path))
    lines = ["[printers.%s]" % _toml_key(args.name)]
    for key in ("uri", "via", "port", "path", "dpi", "format"):
        v = getattr(args, key)
        if v is None:
            continue
        lines.append("%s = %d" % (key, v) if key in ("port", "dpi")
                     else '%s = "%s"' % (key, v))
    text = "\n".join(lines) + "\n"
    parent = os.path.dirname(cfg_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    existing = ""
    if os.path.exists(cfg_path):
        with open(cfg_path, encoding="utf-8") as f:
            existing = f.read()
    if existing:
        pad = "" if existing.endswith("\n") else "\n"
        text = pad + "\n" + text
    with open(cfg_path, "a", encoding="utf-8") as f:
        f.write(text)
    print("added printer '%s' to %s" % (args.name, cfg_path))


def _short_instance(name):
    """'EPSON ET-2850._ipps._tcp.local.' -> 'EPSON ET-2850'."""
    low = name.lower()
    for suffix in ("._ipps._tcp.local.", "._ipp._tcp.local."):
        if low.endswith(suffix):
            return name[: -len(suffix)]
    return name


def cmd_discover(args):
    """Browse mDNS for IPP/IPPS printers and print one line per printer:
    NAME  ipp(s)://host:port/path  (via ipp|ipps). Exit 1 when nothing
    answers — normally a router with client-to-client isolation on."""
    printers = mdns.browse(timeout=args.timeout)
    if not printers:
        sys.exit("no printers found — mDNS may be blocked between you and "
                 "the LAN; try ippcli --via <host> status")
    for name, host, port, tls, path in printers:
        scheme = "ipps" if tls else "ipp"
        if ":" in host:                      # IPv6 literal needs brackets
            host = "[%s]" % host
        print("%-32s  %s://%s:%d%s  (via %s)"
              % (_short_instance(name), scheme, host, port, path, scheme))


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


def _pos_int(s):
    """argparse type: integer >= 1 (for number-up, copies)."""
    try:
        n = int(s)
    except ValueError:
        raise argparse.ArgumentTypeError("expected an integer, got '%s'" % s)
    if n < 1:
        raise argparse.ArgumentTypeError("must be >= 1, got %d" % n)
    return n


def build_parser():
    """Full ippcli parser (extracted so flag rules are testable offline)."""
    ap = argparse.ArgumentParser(prog="ippcli", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--uri"); ap.add_argument("--host"); ap.add_argument("--port", type=int, default=631)
    ap.add_argument("--path", default="/ipp/print")
    ap.add_argument("--plain", action="store_true", help="ipp:// without TLS")
    ap.add_argument("--via", metavar="user@sshhost", help="reach the printer through an SSH tunnel")
    ap.add_argument("--printer", metavar="NAME",
                    help="configured printer alias (or pass it bare: ippcli epson status)")
    ap.add_argument("--config", metavar="PATH",
                    help="printer alias config (default $XDG_CONFIG_HOME/ippcli.toml, "
                         "or $IPPCLI_CONFIG)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def sp(cmd):
        q = sub.add_parser(cmd)
        q.add_argument("--config", metavar="PATH", help=argparse.SUPPRESS)
        return q

    sp("status")
    p = sp("print")
    p.add_argument("files", nargs="+")
    p.add_argument("--pages")
    p.add_argument("--format", help="force document-format (e.g. application/pdf, image/pwg-raster)")
    p.add_argument("--dpi", type=int, default=None, help="raster dpi (default: alias/config, else 300)")
    p.add_argument("--sides", choices=SIDES,
                   help="duplex mode, sent as IPP sides (default: printer's own)")
    cg = p.add_mutually_exclusive_group()
    cg.add_argument("--color", action="store_true",
                    help="force color output (print-color-mode=color)")
    cg.add_argument("--gray", action="store_true",
                    help="force grayscale output (print-color-mode=process-monochrome)")
    p.add_argument("--quality", choices=("draft", "normal", "high"),
                   help="print-quality preset")
    p.add_argument("--number-up", type=_pos_int, metavar="N",
                   help="N page(s) per sheet (IPP number-up)")
    p.add_argument("--copies", type=_pos_int, metavar="N",
                   help="N copies of each job (IPP copies)")
    p.add_argument("--no-wait", action="store_true")
    p.add_argument("--job-timeout", type=int, default=300,
                   help="seconds to wait for a job to reach a terminal state "
                        "before reporting PEND (default 300; a duplex/raster "
                        "job can need 60s+ incl. re-feed)")
    sp("printers")
    a = sp("add")
    a.add_argument("name")
    a.add_argument("--uri", required=True)
    a.add_argument("--via")
    a.add_argument("--port", type=int)
    a.add_argument("--path")
    a.add_argument("--dpi", type=int)
    a.add_argument("--format")
    d = sp("discover")
    d.add_argument("--timeout", type=float, metavar="SECS", default=2.0,
                   help="seconds to listen for mDNS answers (default 2)")
    return ap


def main():
    argv = sys.argv[1:]
    # config is needed before argparse to decide whether the first bare
    # token is a printer alias (malformed TOML errors here, with its path).
    pre, _ = scan_root(argv)
    pre_cfg = load_config(config_path(pre.get("--config")))
    printer, argv = pull_printer(argv, set(config_printers(pre_cfg)))

    args = build_parser().parse_args(argv)

    if not getattr(args, "printer", None):
        args.printer = printer
    cfg_path = config_path(args.config or pre.get("--config"))
    cfg = load_config(cfg_path)

    if args.cmd == "printers":
        cmd_printers(cfg, cfg_path)
        return
    if args.cmd == "add":
        cmd_add(args, cfg, cfg_path)
        return
    if args.cmd == "discover":
        cmd_discover(args)
        return

    target = resolve_target(args, cfg)
    args.dpi, args.format = target.dpi, target.format
    args.sides, args.color_mode = target.sides, target.color_mode
    args.quality, args.number_up, args.copies = (target.quality,
                                                 target.number_up, target.copies)
    prn = open_printer(target)
    if args.cmd == "status":
        cmd_status(prn, args)
    else:
        cmd_print(prn, args)


if __name__ == "__main__":
    main()
