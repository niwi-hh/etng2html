# etng2html-web

A small web front end for the [etng2html](https://github.com/) converter.
A teacher uploads an Easiteach file (`.etng` / `.etnt`), picks a few options
if needed, and gets back one self-contained HTML file that runs offline in a
browser. Optionally the file can be shared permanently inside the school
network, with a QR code for the whiteboard.

This is the web front end of the **etng2html** project. Converter and front end
are one project and one repository; `web/` is only the folder they live in.
The installer in the repository root installs both.

* Standard library only, no framework, no JavaScript in the pages.
* One worker process per conversion — the converter is not reentrant.
* No login, no cookies. Meant for a trusted local network.

## Requirements

* Debian 12/13 or Ubuntu 22.04/24.04, Python 3.11 or newer
* `python3-pil` and `python3-numpy` — the converter needs both; without
  numpy the pixel effects and the colour key silently stay unused
* `qrencode` for the QR codes — the service also runs without it and then
  shows the address as text instead of a code
* About 1 GB of RAM for two parallel conversions (a 35 MB source file peaks
  at roughly 350 MB)

The installer asks before adding any of these with `apt`.

## Install

From the repository root:

```sh
sudo ./install.sh
```

That is the whole installation. The script

* asks before installing missing packages with `apt` (`--yes` skips the
  question, `--no-packages` never touches apt),
* installs the converter to `/opt/etng2html/etng2html.py`,
* installs the front end to `/opt/etng2html-web/`,
* creates the system user `etng2html` and the data directory,
* writes `/etc/etng2html-web/config.ini` on first run,
* installs and starts the systemd unit `etng2html-web.service`.

The paths come from the configuration file; the defaults are what the
installer creates. Nothing else has to be prepared by hand.

## Configuration

`/etc/etng2html-web/config.ini`, see `config.example.ini` for every key and
its default. The important ones:

| Key | Default | Meaning |
| --- | --- | --- |
| `server.port` | `8090` | Port of the web interface |
| `paths.converter` | `/opt/etng2html/etng2html.py` | The converter |
| `paths.data_dir` | `/var/lib/etng2html-web` | Uploads, results, shares |
| `limits.max_upload_mb` | `60` | Upload size limit |
| `limits.max_parallel` | `2` | Conversions at the same time |
| `limits.retention_hours` | `24` | Lifetime of jobs, not of shares |

The address used in share links and QR codes is **detected automatically**
(the address of the default route), there is nothing to configure.

After a change: `sudo systemctl restart etng2html-web`.

## Using it

1. Open `http://<server>:8090/` in the school network.
2. Choose the file, press *Convert*.
3. Wait for *Done* — a 35 MB file takes about one second, the page refreshes
   itself while the job runs.
4. Download the HTML file, or share it permanently.

The page follows the browser language (German, English, French, Spanish,
English as fallback). All options sit under *Advanced options*; the defaults
are what the converter does anyway.

### Permanent shares

*Without* sharing, everything is deleted after 24 hours.

With sharing, the file is copied to a permanent store and gets an address
with a random 10-character code plus a QR code. Two codes are shown:

* **share code** — part of the address and the QR code, everyone may know it
* **delete code** — shown only on the job page and in the box you should
  print; without it the share cannot be removed

Removal: open `/remove`, enter both codes, confirm. The address stops
working immediately. If the delete code is lost, only the administrator can
remove the share — by deleting its directory (see below). There is no user
management by design.

## Where the files are

```
/var/lib/etng2html-web/jobs/<id>/upload/    the uploaded file
/var/lib/etng2html-web/jobs/<id>/out/       the converted index.html
/var/lib/etng2html-web/jobs/<id>/report.json
/var/lib/etng2html-web/jobs/<id>/log.txt    converter output
/var/lib/etng2html-web/jobs/<id>/status.json
/var/lib/etng2html-web/share/<code>/        permanent shares
```

Jobs older than `retention_hours` are removed by the service itself
(every ten minutes and once at start). Permanent shares are never removed.

Removing a share by hand (lost delete code):

```sh
sudo rm -rf /var/lib/etng2html-web/share/<code>
```

## What is checked before the converter runs

Cheap checks only — this is a local service, not an internet-facing one:

* the name ends in `.etng` or `.etnt`
* the file starts with the ZIP signature
* it really is a ZIP and contains `content.xml`
* at most 5000 entries and at most 400 MB unpacked (zip bomb guard)
* the upload size is counted while writing, not trusted from the request
* file names are reduced to letters, digits, `.`, `_`, `-` (no path parts)
* the service runs as its own user, systemd hardening keeps it inside its
  data directory (`ProtectSystem=strict`, `PrivateTmp`, `NoNewPrivileges`)
* no cookies anywhere, so a manipulated HTML file has nothing to steal
* at most `max_parallel` conversions run at once, at most `max_queue` wait

Not done on purpose: virus scanning, seccomp profiles, a sandbox around the
converter. The converter is the only program that touches an upload.

## Tests

```sh
python3 tests/test_web.py
```

The suite starts a real server on a free port with a throw-away data
directory. The end-to-end case needs a real `.etng` file: point
`ETNG2HTML_SAMPLE` at one, or drop one into the repository's `tests/material`.
Following the project rule "not present is never a failure", the case is
skipped when no such file exists — the test ships without any sample data.

## Updating

```sh
git pull
sudo ./install.sh
```

The data directory and the configuration are untouched. A converter update
alone does not even need the restart that the installer performs: every job
loads the converter from disk.

## License

MIT — see `../LICENSE`.
