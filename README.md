# ippcli — generic command-line IPP printing

Zero-dependency CLI (Python stdlib + Ghostscript only) that prints to any
IPP/IPPS printer without CUPS. Written 2026-11-30 after a night of battling
an Epson ET-2850 that accepted jobs but printed nothing.

## Status
- v1 lives in `bin/ippcli` (also installed at `~/.local/bin/ippcli`).
- Live-verified against the Epson ET-2850 at 192.168.68.64 (Opicina LAN),
  reached through an SSH tunnel:
  `ippcli --via kalc-opicina --host 192.168.68.64 status` works.
- `print` path verified end-to-end in its raw-form ancestors (37-page
  submission set printed successfully with the same primitives).

## What it does
- `status` — printer state, queue, consumables, formats, media.
- `print FILES... [--pages 1,3-8]` — negotiates `document-format` with the
  printer (native PDF → PWG raster → JPEG) and converts locally with Ghostscript.
- `--via user@sshhost` — opens `ssh -N -L` to the printer for hosts the
  printer refuses (the ET-2850 drops TCP from kalc-server but serves kalc-opicina).
- Sends one job at a time and waits for each terminal state (small printers'
  queues collapse under parallel bursts).

## Firmware traps found & handled (all real, all cost a debugging round)
1. **TLS required on 631** (`ipps://`); plain connects get reset. HTTP 80 → HTTPS redirect; no IPP on 443.
2. **IPP response layout**: status code at bytes 2:4 of the IPP body (not 8:10 — requests and responses differ; several probe scripts got "lucky" with a wrong offset).
3. **Ghostscript pwgraster bug**: `gs -dFirstPage=N -dLastPage=N` (N>1) emits a raster **missing the `RaS2` magic** → printer aborts with `document-format-error`. Fingerprint: only page 1 of each document prints. Fix: split to single-page PDFs via `gs -sDEVICE=pdfwrite` first (pdfwrite is immune), then raster; assert the `RaS2PwgRast` magic.
4. **Print-Job returns `successful-ok` (0x0001, not 0x0000)**; treat `< 0x0100` as success. Once ~40 jobs are in its history, the printer returns success **without job-id** — accepted, but untrackable (v1 prints SENT and sleeps 5 s for those).
5. **37 jobs fired at once print nothing** — the queue silently wipes. Serialize: send, poll Get-Job-Attributes to terminal state, next.
6. `document-format` must use value-tag `0x49` (mimeMediaType); `0x44` keyword is rejected. Requests must include the begin-attribute-group tag `0x01`. Get-Jobs (0x000A) is broken on this firmware; Get-Printer-Attributes is 0x000B.
7. No PDF support: formats are `octet-stream, pwg-raster, urf, jpeg, escpr`.

## Known-good raw scripts (predecessors, on kalc-opicina)
- `~/print-pwg2/serial-print.py` — the serial sender that printed the 37-page set.
- `~/print-job/jobstate.py` — single Get-Job-Attributes probe.

## Knowledge base (kalc MCP)
- `local://home-setup/printer-epson-pwg-serial-2026-11-30` (authoritative corrections)
- `local://home-setup/printer-epson-ipp-printing-2026-11-30` (endpoint quirks)
- `local://home-setup/printer-epson-ip-change-2026-11-30` (IP/DHCP notes)

## Discussion topics (open)
- Repo layout & packaging: single-file script vs `pyproject.toml` + `uv tool install`.
- Printer alias config (`~/.config/ippcli.toml`) so daily use is `ippcli epson status`.
- Duplex / color / page-range & n-up options (send IPP ` sides`, `print-color-mode`, `number-up`).
- `ippcli discover` (mDNS `_ipps._tcp`) — needs avahi on the host or raw UDP multicast in stdlib.
- Whether to keep the tool or switch to CUPS (`cups-client` + `lp`) for daily printing.
- Install targets: kalc-server (with `--via`), kalc-opicina (direct), kalc-nas?
- CI/unit tests for the pure codec functions (`_attr`, `_request`, `_parse`, `_dechunk`).

## Test targets
- Epson ET-2850, `ipps://192.168.68.64:631/ipp/print`, via `ssh kalc-opicina`.
  `status` calls are always safe; ask before wasting paper.
