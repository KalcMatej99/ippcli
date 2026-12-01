# ippcli — generic command-line IPP printing

Zero-dependency CLI (Python stdlib + Ghostscript only) that prints to any
IPP/IPPS printer without CUPS. Written 2026-11-30 after a night of battling
an Epson ET-2850 that accepted jobs but printed nothing.

## Status
- v2: single module `src/ippcli.py` (+ `src/mdns.py` for discovery) behind a
  thin `bin/ippcli` shim. 137 offline tests: `.venv/bin/python -m pytest -q`.
- Live-verified end-to-end against the Epson ET-2850 at 192.168.68.64
  (Opicina LAN) through the SSH tunnel: `ippcli epson status`, and real
  prints covering color, `--gray`, `--quality`, `--number-up`, and true
  duplex via `--sides` (2 pages → one sheet, back upright, flips like a book).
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
- A job that outlives `--job-timeout` (default 300 s) reports `PEND`, not
  failure: it may still print; follow it with `ippcli status`.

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
   BitsPerPixel=24, NumColors=3, spec-conformant PWG 5102.4; color bands
   confirmed on paper).
9. **`server-error-0x0507` on Print-Job usually means `server-error-busy`**
   (RFC 2566 §13.1.5.8), not an attribute problem: a wedged job stuck in
   `processing` makes the printer refuse new jobs (`printer-is-accepting-jobs
   = false`, `other-warning`). Get-Jobs is broken (trap 6), so find the stale
   job by probing Get-Job-Attributes per id and Cancel-Job it per-id —
   the RFC's cancel-all (`job-id = 0`) answers `0x0406` on this firmware.
10. **Capability vocab differs from CLI vocab**: `print-color-mode-supported`
    has no `gray` — `--gray` maps to `process-monochrome` (true grayscale,
    no color ink, verified on paper); `print-quality-supported=[4,5]` means
    `draft` gates itself out; absence of `number-up-supported` doesn't mean
    the option is skipped — ippcli imposes n-up itself via `gs pdfwrite`
    (verified on paper). `sides` is advertised as keywords and Print-Job
    accepts the attr, but for raster jobs duplex is driven by the raster
    page headers, not the attr (trap 11).
11. **Duplex is driven by the raster page headers, not the `sides` attr — and
    backs must be rotated**: this firmware (Epson PPDS) accepts
    `sides=two-sided-*` on a PWG raster job, answers `successful-ok`, then
    prints every page simplex. Duplex comes from the per-page PWG 5102.4
    header: `Duplex`/`Tumble` are booleans (1,0 = long-edge; 1,1 =
    short-edge; there is no `Duplex=2`) and `LeadingEdge` is tray geometry
    (0 = short-edge-first for portrait A4). Setting `LeadingEdge=1` by hand
    made the engine wait for a re-feed that never comes: the job stalls in
    `processing` forever until Cancel-Job (costs a sheet and wedges the
    queue, trap 9). The recipe that works, identical to the CUPS driverless
    stack, is ONE gs call with `-dDuplex [-dTumble]
    -scupsBackSideOrientation=Rotated` — gs writes the header flags AND
    pre-rotates the back-page pixels 180°, which is exactly what this
    firmware wants (`pwg-raster-document-sheet-back=rotated`). Two-sided
    jobs also echo the printer's `media-default` as the job `media` attr —
    a Letter-sized raster against an A4 tray confuses the re-feed too.
    Verified on paper: 2 pages → ONE sheet, back upright, flips like a book.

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
