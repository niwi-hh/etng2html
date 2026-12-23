# etng2html

Converts Easiteach Next Generation files (`.etng`, `.etnt`) into a single,
self-contained HTML file that runs offline in a browser — including on tablets.

The project has two parts that install together:

* **etng2html.py** — the converter (one file, no build step)
* **web/** — a small web front end with upload, report, download and a
  permanent share with QR code

## Requirements

* Python 3.11 or newer
* Pillow and numpy — the converter needs both; without numpy the pixel
  effects and the colour key stay unused
* `qrencode` — for the QR codes in the web front end (optional)

On Debian/Ubuntu: `apt install python3 python3-pil python3-numpy qrencode`

## Install

```sh
sudo ./install.sh
```

The installer asks before adding any missing package with `apt`, installs the
converter to `/opt/etng2html/etng2html.py` and the front end to
`/opt/etng2html-web/`, creates the system user `etng2html`, writes
`/etc/etng2html-web/config.ini` and starts the systemd unit
`etng2html-web.service`. Run it again to update; data and configuration are
kept.

The address used in share links and QR codes is detected automatically.

## Command line

```sh
python3 etng2html.py file.etng -o out/
```

Writes `out/index.html`. Options:

| Option | Meaning |
| --- | --- |
| `--external` | images as separate files instead of inline |
| `--notes` | also emit the teacher's page notes |
| `--eraser auto\|always\|never` | eraser for handwriting (default: auto) |
| `--lang de\|en\|fr\|es` | pin the interface language of the built file |
| `--tts-lang CODE` | preset for speech output, e.g. `de` |
| `--transformation` | handles to rotate and scale unlocked objects |
| `--profile FILE` | per-object adjustments (colour changes) |
| `--widget-bar` | also draw the control bar of the picture puzzle |
| `--audio-link` | link audio files instead of embedding them |

Without `--lang` the built file follows the browser language of the PC that
opens it.

## Web front end

`http://<server>:8090/` — upload, convert, download. Everything else is
behind the *Advanced options* disclosure; the defaults are what the converter
does anyway.

A finished job can be shared permanently: the file gets an address with a
random code and a QR code for the whiteboard, plus a delete code for removing
the share later. Jobs and unshared results are removed after 24 hours.

The front end has no login and no HTTPS — it is meant for a trusted local
network.

## What the converter reports

Every conversion returns a report: pages, object counts, click effects, and
what could **not** be converted or was missing. The command line prints it,
the web front end shows it under *Report*.

## Repository layout

```
etng2html.py    the converter
install.sh      installs converter and front end, sets up the service
publish.sh      builds a clean tree for a release
web/            the web front end (see web/README.md)
LICENSE         MIT
```

## Tests

```sh
python3 web/tests/test_web.py
```

The web tests start a real server on a free port. The end-to-end case needs a
real `.etng` file: point `ETNG2HTML_SAMPLE` at one, otherwise it is skipped.

## License

MIT — use it, change it, ship it, including in closed-source and commercial
products. Keep the copyright notice. See `LICENSE`.
