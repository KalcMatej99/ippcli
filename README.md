# ippcli — generic command-line IPP printing

Zero-dependency CLI (Python stdlib + Ghostscript only) that prints to any
IPP/IPPS printer without CUPS. Written 2026-11-30 after a night of battling
an Epson ET-2850 that accepted jobs but printed nothing.

## Status
- v2: single module `src/ippcli.py` (+ `src/mdns.py` for discovery) behind a
  thin `bin/ippcli` shim. 123 offline tests: `.venv/bin/python -m pytest -q`.
- Live-verified end-to-end against the Epson ET-2850 at 192.168.68.64
  (Opicina LAN) through the SSH tunnel: `ippcli epson status`, and real
  prints covering color, `--gray`, `--quality`, `--sides`, `--number-up`.
- Configured via `~/.config/ippcli.toml` (`ippcli add`), daily use is
  `ippcli epson print file.pdf`.

## What it does
- `ippcli [printer] status` — printer state, queue, consumables, formats, media.
- `ippcli [printer] print FILES... [--pages 1,3-8] [--sides two-sided-long-edge]
  [--color|--gray|--mono] [--quality draft|normal|high] [--number-up N]
  [--copies N]` — negotiates `document-format` with the printer (native PDF →
  PWG raster → JPEG), converts locally with Ghostscript, and capability-gates
  every option against the printer's advertised `*-supported` attributes
  (an unsupported request fails fast with the supported list, never wastes paper).
- `ippcli printers` / `ippcli add NAME --uri ... [--via ...]` — aliases in
  `~/.config/ippcli.toml`; `default =` picks the everyday printer.
- `ippcli discover` — raw stdlib mDNS browse/resolve for `_ipps._tcp` /
  `_ipp._tcp` (run it on a host on the printer's LAN — multicast does not
  cross the SSH tunnel).
- `--via user@sshhost` — opens `ssh -N -L` to the printer for hosts the
  printer refuses (the ET-2850 drops TCP from kalc-server but serves kalc-opicina).
- Sends one job at a time and waits for each terminal state (small printers'
  queues collapse under parallel bursts). Multi-page options (`--sides`,
  `--number-up`) bundle the selected pages into ONE job via `gs pdfwrite`.

## Firmware traps found & handled (all real, all cost a debugging round)
1. **TLS required on 631** (`ipps://`); plain connects get reset. HTTP 80 → HTTPS redirect; no IPP on 443.
2. **IPP response layout**: status code at bytes 2:4 of the IPP body (not 8:10 — requests and responses differ; several probe scripts got "lucky" with a wrong offset).
3. **Ghostscript pwgraster bug**: `gs -dFirstPage=N -dLastPage=N` (N>1) emits a raster **missing the `RaS2` magic** → printer aborts with `document-format-error`. Fingerprint: only page 1 of each document prints. Fix: split to single-page PDFs via `gs -sDEVICE=pdfwrite` first (pdfwrite is immune), then raster; assert the `RaS2PwgRast` magic.
4. **Print-Job returns `successful-ok` (0x0001, not 0x0000)**; treat `< 0x0100` as success. Once ~40 jobs are in its history, the printer returns success **without job-id** — accepted, but untrackable (v1 prints SENT and sleeps 5 s for those).
5. **37 jobs fired at once print nothing** — the queue silently wipes. Serialize: send, poll Get-Job-Attributes to terminal state, next.
6. `document-format` must use value-tag `0x49` (mimeMediaType); `0x44` keyword is rejected. Requests must include the begin-attribute-group tag `0x01`. Get-Jobs (0x000A) is broken on this firmware; Get-Printer-Attributes is 0x000B.
7. No PDF support: formats are `octet-stream, pwg-raster, urf, jpeg, escpr`.
8. **PWG raster colorspace**: the printer advertises
   `pwg-raster-document-type-supported=[sgray_8, srgb_8]`, but gs's
   `pwgraster` device (it *is* the CUPS device, `gdevcups.c`) defaults to
   1-bit **Black** raster — every job then prints black-ink-only no matter
   what `print-color-mode` says. Force srgb_8:
   `gs -sDEVICE=pwgraster -dcupsColorSpace=19 -dcupsBitsPerColor=8`
   (needs gs ≥ 10 against libcups ≥ 2.4; verified header ColorSpace=19,
   BitsPerPixel=24, NumColors=3, spec-conformant PWG 5102.4).
9. **`server-error-0x0507` on Print-Job usually means `server-error-busy`**
   (RFC 2566 §13.1.5.8), not an attribute problem: a wedged job stuck in
   `processing` makes the printer refuse new jobs (`printer-is-accepting-jobs
   = false`, `other-warning`). Get-Jobs is broken (trap 6), so find the stale
   job by probing Get-Job-Attributes per id and Cancel-Job it per-id —
   the RFC's cancel-all (`job-id = 0`) answers `0x0406` on this firmware.
10. **Capability vocab differs from CLI vocab**: `print-color-mode-supported`
    has no `gray` — `--gray` maps to `process-monochrome` (true grayscale,
    no color ink); `print-quality-supported=[4,5]` means `draft` gates itself
    out; `number-up-supported` absence does not necessarily mean ignored
    (tray verdict for jobs 3/4 pending). `sides` is advertised as keywords and
    Print-Job **accepts the keyword encoding** once the queue is unwedged
    (trap 9).

## Known-good raw scripts (predecessors, on kalc-opicina)
- `~/print-pwg2/serial-print.py` — the serial sender that printed the 37-page set.
- `~/print-job/jobstate.py` — single Get-Job-Attributes probe.

## Knowledge base (kalc MCP)
- `local://home-setup/printer-epson-pwg-serial-2026-11-30` (authoritative corrections)
- `local://home-setup/printer-epson-ipp-printing-2026-11-30` (endpoint quirks)
- `local://home-setup/printer-epson-ip-change-2026-11-30` (IP/DHCP notes)

## Discussion topics (open)
- Whether to keep the tool or switch to CUPS (`cups-client` + `lp`) for daily printing.
- Install targets: kalc-server (with `--via`), kalc-opicina (direct), kalc-nas?

Resolved in v2: repo layout (`src/` + shim), alias config, duplex/color/gray/
quality/n-up/copies options, stdlib-mDNS `discover`, and the offline test suite.

## Test targets
- Epson ET-2850, `ipps://192.168.68.64:631/ipp/print`, via `ssh kalc-opicina`.
  `status` calls are always safe; ask before wasting paper.
