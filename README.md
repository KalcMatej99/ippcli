# ippcli — command-line IPP printing, no CUPS

Zero-dependency CLI that prints to any IPP/IPPS printer over the network
using only the Python standard library and Ghostscript — no CUPS, no
drivers, no `lpadmin`. Written 2026-11-30 after a night of battling an
Epson ET-2850 that accepted jobs but printed nothing: the fix turned out to
be speaking IPP directly, correctly, and knowing exactly where the
firmware lies.

Requires Python 3.11+ (for `tomllib`) and Ghostscript on `PATH` (used to
convert PDFs to the printer's best supported format and to select/merge
pages; raw `.pwg`/`.jpg` files are sent as-is and need no conversion).

## Why not CUPS

CUPS is a print *server*: daemons, queues, driver matching, PPDs. If you
just want `ippcli print file.pdf` to hit a network printer — including one
behind an SSH tunnel, from a machine that shouldn't run a spooler — this is
less machinery for the same result. It speaks IPP as binary HTTP POSTs
(TLS for `ipps://`), negotiates formats, and gates every option against
what the printer actually advertises.

## Install

Once the repo is public:

```sh
pipx install git+https://github.com/KalcMatej99/ippcli.git
# or, in any virtualenv:
pip install git+https://github.com/KalcMatej99/ippcli.git
```

No-install option: clone the repo and run the shim directly — it puts
`src/` on `sys.path`, no installation step at all:

```sh
./bin/ippcli --help
```

Both give you the same commands; Ghostscript must be installed separately
(`apt install ghostscript` / `brew install ghostscript`).

## Quickstart

Point it at a printer by host (default IPP path `/ipp/print`, TLS implied
unless `--plain`) or by full URI:

```sh
ippcli --host 192.168.1.50 status
ippcli --host 192.168.1.50 print doc.pdf
ippcli --uri ipps://printer.local:631/ipp/print print a.pdf b.pwg
```

`status` is read-only and always safe: printer state, queue, consumables,
supported formats and media.

## Printer aliases (`~/.config/ippcli.toml`)

Configure a printer once, then `ippcli epson print file.pdf`:

```sh
ippcli add epson --uri ipps://192.168.1.50:631/ipp/print
ippcli printers            # list aliases (config only, no network)
```

The config file (`$XDG_CONFIG_HOME/ippcli.toml`, overridable with
`--config PATH` or `$IPPCLI_CONFIG`):

```toml
default = "epson"          # used when no printer is named

[printers.epson]
uri = "ipps://192.168.1.50:631/ipp/print"
via = "bastion"            # optional: opens the SSH tunnel automatically
dpi = 300                  # optional print defaults (flags still win)
format = "image/pwg-raster"  # optional: force document-format
```

## Printers reachable only from another host (`--via`)

Some printers (the ET-2850 among them) accept connections from machines on
their own LAN but drop TCP from others. `--via user@sshhost` opens an
`ssh -N -L` local-forward through that host for the duration of the
command and connects through it:

```sh
ippcli --via bastion --host 192.168.1.50 print doc.pdf
```

Store it per-alias with `via = "bastion"` (or `ippcli add NAME --via ...`)
and every command tunnels transparently.

## discover

`ippcli discover` browses and resolves `_ipps._tcp` / `_ipp._tcp` with raw
stdlib mDNS multicast (`--timeout SECS`, default 2). Multicast does not
cross SSH tunnels, so run it on a host that sits on the printer's LAN.

## Print options

Every option below is checked against the printer's advertised
`*-supported` attributes *before* sending — an unsupported request fails
fast with the supported list instead of wasting paper.

| Option | Meaning |
|---|---|
| `--pages SPEC` | page selection per file, e.g. `1,3,5-8` (default: all) |
| `--sides MODE` | `simplex`, `two-sided-long-edge`, `two-sided-short-edge` (default: printer's own) |
| `--color` / `--gray` | force `color` / `process-monochrome` (true grayscale, no color ink) |
| `--quality LVL` | `draft`, `normal`, `high` (gated on `print-quality-supported`) |
| `--number-up N` | N pages per sheet |
| `--copies N` | copies of each job (IPP `copies`) |
| `--format MIME` | force `document-format` (e.g. `application/pdf`, `image/pwg-raster`) |
| `--dpi N` | raster DPI (default: alias config, else 300) |
| `--no-wait` | report `SENT` and return without waiting for the job |
| `--job-timeout SECS` | wait per job before reporting `PEND` (default 300) |

`--pages`, `--sides`, and `--number-up` on the same run bundle the
selected pages into ONE job via `gs pdfwrite` — a duplex 4-up job is a
single document, as any real driver would send it.

**PEND semantics.** A job that outlives `--job-timeout` reports `PEND`,
not failure — it was accepted and may still be printing (a duplex raster
job can legitimately need 60 s+ including re-feed). Follow it up with
`ippcli status`. Similarly, some firmwares accept a job and answer
`successful-ok` with no job-id: ippcli reports `SENT` and pauses before the
next file, because such jobs are accepted but untrackable.

Jobs are sent one at a time, each tracked to a terminal state — small
printers' queues silently collapse under parallel bursts (see trap 5).

**Exit codes:** `0` when everything succeeded or is still `PEND`/`SENT`
(accepted), `1` when any job failed or on usage/config errors.

## How it works

1. **Capability fetch.** `Get-Printer-Attributes` for `document-format-supported`
   and the `*-supported` attributes for everything you asked for.
2. **Format negotiation.** Native PDF if advertised; otherwise PWG raster,
   then JPEG — whatever the printer will actually accept.
3. **Local conversion with Ghostscript.** Page selection, n-up/duplex
   merging (`pdfwrite`), then rastering at the requested DPI, with format
   correctness asserted (trap 3, trap 8, trap 11).
4. **Capability gating.** Unsupported combinations fail before the network
   write, printing what the printer does support.
5. **Serial submission.** One Print-Job at a time; poll
   `Get-Job-Attributes` to a terminal state; then the next file.

## Firmware traps found & handled (all real, all cost a debugging round)

1. **TLS required on 631** (`ipps://`); plain connects get reset. HTTP 80 →
   HTTPS redirect; no IPP on 443.
2. **IPP response layout**: status code at bytes 2:4 of the IPP body (not
   8:10 — requests and responses differ; several probe scripts got "lucky"
   with a wrong offset).
3. **Ghostscript pwgraster bug**: `gs -dFirstPage=N -dLastPage=N` (N>1)
   emits a raster **missing the `RaS2` magic** → printer aborts with
   `document-format-error`. Fingerprint: only page 1 of each document
   prints. Fix: split to single-page PDFs via `gs -sDEVICE=pdfwrite` first
   (pdfwrite is immune), then raster; assert the `RaS2PwgRast` magic.
4. **Print-Job returns `successful-ok` (0x0001, not 0x0000)**; treat
   `< 0x0100` as success. Once ~40 jobs are in its history, the printer
   returns success **without job-id** — accepted, but untrackable (ippcli
   prints `SENT` and sleeps 5 s for those).
5. **37 jobs fired at once print nothing** — the queue silently wipes.
   Serialize: send, poll Get-Job-Attributes to terminal state, next.
6. `document-format` must use value-tag `0x49` (mimeMediaType); `0x44`
   keyword is rejected. Requests must include the begin-attribute-group tag
   `0x01`. Get-Jobs (0x000A) is broken on this firmware;
   Get-Printer-Attributes is 0x000B.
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
   = false`, `other-warning`). Get-Jobs is broken (trap 6), so find the
   stale job by probing Get-Job-Attributes per id and Cancel-Job it per-id —
   the RFC's cancel-all (`job-id = 0`) answers `0x0406` on this firmware.
10. **Capability vocab differs from CLI vocab**:
    `print-color-mode-supported` has no `gray` — `--gray` maps to
    `process-monochrome` (true grayscale, no color ink, verified on paper);
    `print-quality-supported=[4,5]` means `draft` gates itself out; absence
    of `number-up-supported` doesn't mean the option is skipped — ippcli
    imposes n-up itself via `gs pdfwrite` (verified on paper). `sides` is
    advertised as keywords and Print-Job accepts the attr, but for raster
    jobs duplex is driven by the raster page headers, not the attr (trap 11).
11. **Duplex is driven by the raster page headers, not the `sides` attr —
    and backs must be rotated**: this firmware (Epson PPDS) accepts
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

## Verified against

Epson ET-2850 (`ipps://…/ipp/print` through an SSH tunnel): `status`, and
real prints covering color, `--gray`, `--quality`, `--number-up`, and true
duplex via `--sides` — verified on paper. The 137-test suite runs fully
offline (protocol encoding, capability gating, config, page specs).

## Development

```sh
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'    # or just: pip install pytest
.venv/bin/python -m pytest -q        # 137 tests, offline, no printer needed
```

## License

MIT — see [LICENSE](LICENSE).
