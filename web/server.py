#!/usr/bin/env python3
"""etng2html-web -- a small web front end for the etng2html converter.

Upload an Easiteach file, pick options, get a self-contained HTML file back,
optionally share it permanently with a QR code.

Standard library only. The converter is not reentrant (module level caches),
so every job runs in its own worker process.

    python3 server.py [--config /etc/etng2html-web/config.ini]
"""
import argparse
import configparser
import hashlib
import html
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.parse
import zipfile

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
STRINGS_PATH = os.path.join(HERE, 'strings.json')
WORKER = os.path.join(HERE, 'worker.py')

# code alphabet: no 0/o, 1/l/i -- the codes get written down and typed in
ALPHABET = 'abcdefghjkmnpqrstuvwxyz23456789'
CODE_LEN = 10

LANGS = ('de', 'en', 'fr', 'es')
LANG_NAMES = {'de': 'Deutsch', 'en': 'English', 'fr': 'Français', 'es': 'Español'}


def log(msg):
    stamp = time.strftime('%Y-%m-%d %H:%M:%S')
    print(f'{stamp} {msg}', file=sys.stderr, flush=True)


def esc(value):
    return html.escape(str(value), quote=True)


# --------------------------------------------------------------------------
# configuration
# --------------------------------------------------------------------------

class Settings:
    """Settings from an ini file; every value has a working default."""

    def __init__(self, path=None):
        cp = configparser.ConfigParser()
        if path and os.path.exists(path):
            cp.read(path, encoding='utf-8')

        def get(section, key, default):
            return cp.get(section, key, fallback=default)

        self.host = get('server', 'host', '0.0.0.0')
        self.port = int(get('server', 'port', '8090'))
        self.converter = get('paths', 'converter', '/opt/etng2html/etng2html.py')
        self.data_dir = get('paths', 'data_dir', '/var/lib/etng2html-web')
        self.qrencode = get('paths', 'qrencode', 'qrencode')
        self.max_upload_mb = int(get('limits', 'max_upload_mb', '60'))
        self.max_parallel = max(1, int(get('limits', 'max_parallel', '2')))
        self.max_queue = int(get('limits', 'max_queue', '10'))
        self.timeout_minutes = int(get('limits', 'timeout_minutes', '10'))
        self.retention_hours = int(get('limits', 'retention_hours', '24'))
        self.max_zip_entries = int(get('limits', 'max_zip_entries', '5000'))
        self.max_unpacked_mb = int(get('limits', 'max_unpacked_mb', '400'))


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------

def local_ip():
    """The address this host uses for outgoing traffic -- the one that works.

    A UDP socket that is never sent picks the interface of the default route;
    it fails only when there is no route at all, and then the host name is the
    next best guess.
    """
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(('192.0.2.1', 9))       # TEST-NET-1, nothing is sent
            return s.getsockname()[0]
        finally:
            s.close()
    except OSError:
        pass
    try:
        return socket.gethostbyname(socket.gethostname())
    except OSError:
        return '127.0.0.1'


def sanitize_name(name):
    """Reduce an uploaded file name to something harmless for the file system.

    Letters and digits stay as they are, including umlauts and other scripts:
    a German teacher expects "Wendeblättchen", not "Wendeblattchen". What
    goes is everything that could reach the file system: path separators,
    control characters, quotes, colons.
    """
    name = os.path.basename(name.replace('\\', '/'))
    stem, ext = os.path.splitext(name)
    stem = unicodedata.normalize('NFC', stem)
    kept = []
    for ch in stem:
        if ch.isalnum() or ch in '._-':
            kept.append(ch)
        elif ch.isspace():
            kept.append('_')
    stem = re.sub(r'_{2,}', '_', ''.join(kept)).strip('._-')[:80]
    ext = re.sub(r'[^A-Za-z0-9.]', '', ext).lower()
    return (stem or 'datei') + ext


def new_code():
    return ''.join(secrets.choice(ALPHABET) for _ in range(CODE_LEN))


def output_name(source_name):
    """Name of the converted file: the source stem plus .html."""
    return os.path.splitext(source_name)[0] + '.html'


UMLAUTS = {'ä': 'ae', 'ö': 'oe', 'ü': 'ue', 'Ä': 'Ae', 'Ö': 'Oe', 'Ü': 'Ue',
           'ß': 'ss'}


def ascii_fallback(name):
    """Plain ASCII for the old Content-Disposition form (RFC 6266 fallback).

    Modern browsers use the UTF-8 form, but the plain one must not contain
    question marks: a download called "Wendebl?ttchen.html" looks broken.
    """
    name = ''.join(UMLAUTS.get(ch, ch) for ch in name)
    return name.encode('ascii', 'ignore').decode() or 'datei.html'


def key_hash(code, key):
    return hashlib.sha256(f'{code}:{key}'.encode('utf-8')).hexdigest()


def pick_lang(header, available=LANGS, default='en'):
    for part in (header or '').split(','):
        tag = part.split(';')[0].strip().lower().replace('_', '-')
        if not tag:
            continue
        short = tag.split('-')[0]
        if short in available:
            return short
    return default


def decode_header(value):
    try:
        return value.decode('utf-8')
    except UnicodeDecodeError:
        return value.decode('latin-1')


def parse_multipart(body, boundary):
    """Return (fields, files) from a multipart/form-data body.

    Browsers pick a boundary that does not occur in the payload, so a plain
    split is safe. The body is already capped by the caller, which keeps the
    two copies (body + parts) bounded.
    """
    fields, files = {}, {}
    for raw in body.split(b'--' + boundary):
        if not raw or raw.startswith(b'--'):
            continue
        if raw.startswith(b'\r\n'):
            raw = raw[2:]
        if raw.endswith(b'\r\n'):
            raw = raw[:-2]
        head, sep, data = raw.partition(b'\r\n\r\n')
        if not sep:
            continue
        headers = {}
        for line in head.split(b'\r\n'):
            name, _, value = line.partition(b':')
            if name:
                # browsers send the file name as raw UTF-8, not as latin-1
                headers[name.strip().lower().decode('latin-1')] = decode_header(value.strip())
        disposition = headers.get('content-disposition', '')
        name = re.search(r'name="([^"]*)"', disposition)
        filename = re.search(r'filename="([^"]*)"', disposition)
        if not name:
            continue
        if filename is not None:
            files[name.group(1)] = (filename.group(1), data)
        else:
            fields[name.group(1)] = data.decode('utf-8', 'replace')
    return fields, files


def check_easiteach(path, size, cfg):
    """Cheap structural checks before the converter ever sees the file.

    Returns an error key from strings.json, or None when the file looks like
    an Easiteach document.
    """
    if size <= 0:
        return 'err.no_file'
    with open(path, 'rb') as f:
        head = f.read(4)
    if head[:2] != b'PK':
        return 'err.not_zip'
    try:
        with zipfile.ZipFile(path) as z:
            names = z.namelist()
            if 'content.xml' not in names:
                return 'err.no_content'
            if len(names) > cfg.max_zip_entries:
                return 'err.bomb'
            total = sum(info.file_size for info in z.infolist())
            if total > cfg.max_unpacked_mb * 1024 * 1024:
                return 'err.bomb'
    except (zipfile.BadZipFile, OSError):
        return 'err.not_zip'
    return None


# --------------------------------------------------------------------------
# job queue with positions
# --------------------------------------------------------------------------

class JobQueue:
    def __init__(self):
        self.items = []
        self.cond = threading.Condition()

    def put(self, job_id):
        with self.cond:
            self.items.append(job_id)
            self.cond.notify()

    def get(self):
        with self.cond:
            while not self.items:
                self.cond.wait()
            return self.items.pop(0)

    def position(self, job_id):
        with self.cond:
            try:
                return self.items.index(job_id) + 1
            except ValueError:
                return None

    def remove(self, job_id):
        with self.cond:
            if job_id in self.items:
                self.items.remove(job_id)


# --------------------------------------------------------------------------
# the application
# --------------------------------------------------------------------------

class App:
    def __init__(self, cfg):
        self.cfg = cfg
        self.jobs = {}
        self.lock = threading.Lock()
        self.queue = JobQueue()
        self.penalty = {}          # ip -> (failures, blocked until)
        self.strings = json.load(open(STRINGS_PATH, encoding='utf-8'))
        self.base = f'http://{local_ip()}' + ('' if cfg.port == 80 else f':{cfg.port}')
        for sub in ('jobs', 'share', 'tmp'):
            os.makedirs(os.path.join(cfg.data_dir, sub), exist_ok=True)
        self._version_cache = (0.0, '?')
        self.qr_cache = {}
        self.recover()

    # -- text ------------------------------------------------------------
    def t(self, lang, key, **kwargs):
        table = self.strings.get(lang) or self.strings['en']
        text = table.get(key) or self.strings['en'].get(key, key)
        return text.format(**kwargs) if kwargs else text

    # -- converter version ------------------------------------------------
    def converter_version(self):
        """Read the VERSION constant of the installed converter.

        Cached for a minute so a converter update shows up without a restart.
        """
        stamp, cached = self._version_cache
        if time.time() - stamp < 60:
            return cached
        version = '?'
        try:
            with open(self.cfg.converter, encoding='utf-8') as f:
                for line in f:
                    if line.startswith('VERSION'):
                        version = line.split('=', 1)[1].strip().strip('\'"')
                        break
        except OSError:
            version = '?'
        self._version_cache = (time.time(), version)
        return version

    # -- paths ------------------------------------------------------------
    def jobdir(self, job_id):
        return os.path.join(self.cfg.data_dir, 'jobs', job_id)

    def sharedir(self, code):
        return os.path.join(self.cfg.data_dir, 'share', code)

    def share_url(self, code):
        """Short address for the students -- the code alone identifies the file.

        The file name is not part of it: it made the address long and the QR
        code denser for no gain. The name still arrives in the browser via
        Content-Disposition, so saving the file keeps it.
        """
        return f'{self.base}/s/{code}'

    # -- jobs -------------------------------------------------------------
    def new_job(self, name, size, options):
        """Create the job record. The caller queues it once the upload is in place."""
        job_id = secrets.token_hex(8)
        job = {
            'id': job_id, 'name': name, 'size': size,
            'options': options, 'state': 'queued', 'created': time.time(),
            'started': None, 'finished': None, 'error': None, 'seconds': None,
            'report': None, 'pid': None,
        }
        os.makedirs(os.path.join(self.jobdir(job_id), 'upload'), exist_ok=True)
        with self.lock:
            self.jobs[job_id] = job
        self.save(job)
        return job

    def save(self, job):
        """Persist the job state; the page also works after a restart."""
        path = os.path.join(self.jobdir(job['id']), 'status.json')
        data = {k: v for k, v in job.items() if k not in ('report', 'detail')}
        tmp = path + '.tmp'
        try:
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump(data, f, ensure_ascii=False, indent=1)
            os.replace(tmp, path)
        except OSError as exc:
            log(f'cannot write status for {job["id"]}: {exc}')

    def get_job(self, job_id):
        with self.lock:
            job = self.jobs.get(job_id)
        if job:
            return job
        path = os.path.join(self.jobdir(job_id), 'status.json')
        if not os.path.exists(path):
            return None
        try:
            with open(path, encoding='utf-8') as f:
                job = json.load(f)
        except (OSError, ValueError):
            return None
        # the report is not part of status.json (it can be large); after a
        # restart it has to be read back from disk, or the page would show
        # "0 pages" and "nothing missing" for a finished job.
        job['report'] = None
        if job.get('state') == 'done':
            report = self.read_report(self.jobdir(job_id)) or {}
            job['report'] = report.get('report')
            job['seconds'] = job.get('seconds') or report.get('seconds')
        with self.lock:
            self.jobs[job_id] = job
        return job

    def recover(self):
        """After a restart no worker is running: unfinished jobs are lost."""
        root = os.path.join(self.cfg.data_dir, 'jobs')
        for job_id in os.listdir(root):
            path = os.path.join(root, job_id, 'status.json')
            if not os.path.exists(path):
                continue
            try:
                with open(path, encoding='utf-8') as f:
                    data = json.load(f)
            except (OSError, ValueError):
                continue
            if data.get('state') in ('queued', 'running'):
                data['state'] = 'failed'
                data['error'] = 'err.restarted'
                with open(path, 'w', encoding='utf-8') as f:
                    json.dump(data, f, ensure_ascii=False, indent=1)
                log(f'job {job_id} marked failed (server restarted)')

    # -- shares -----------------------------------------------------------
    def shares_of(self, job_id):
        path = os.path.join(self.jobdir(job_id), 'shares.json')
        try:
            with open(path, encoding='utf-8') as f:
                return json.load(f)
        except (OSError, ValueError):
            return []

    def save_shares(self, job_id, shares):
        path = os.path.join(self.jobdir(job_id), 'shares.json')
        with open(path, 'w', encoding='utf-8') as f:
            json.dump(shares, f, ensure_ascii=False, indent=1)

    def create_share(self, job):
        """Copy the result into the permanent store; return (code, key)."""
        shares = self.shares_of(job['id'])
        if shares:
            return shares[0]['code'], shares[0]['key']
        code, key = new_code(), new_code()
        target = self.sharedir(code)
        os.makedirs(target, exist_ok=True)
        shutil.copyfile(os.path.join(self.jobdir(job['id']), 'out', 'index.html'),
                        os.path.join(target, 'index.html'))
        meta = {
            'code': code, 'name': job['name'], 'size': job['size'],
            'created': time.time(), 'permanent': True, 'job': job['id'],
            'delete_hash': key_hash(code, key),
        }
        with open(os.path.join(target, 'meta.json'), 'w', encoding='utf-8') as f:
            json.dump(meta, f, ensure_ascii=False, indent=1)
        # the plain text key lives with the job only (deleted after a day)
        shares.append({'code': code, 'key': key, 'created': meta['created']})
        self.save_shares(job['id'], shares)
        log(f'share {code} created for job {job["id"]}')
        return code, key

    def find_share_by_key(self, key):
        """Find a share by its delete code alone.

        The code is the capability: whoever has it may remove the share. Two
        codes were one step too many for a teacher at the whiteboard, so the
        share code is no longer asked for. The lookup walks the share
        directories -- a few dozen at most, each with a small meta.json.
        """
        if not key:
            return None, None
        root = os.path.join(self.cfg.data_dir, 'share')
        try:
            codes = os.listdir(root)
        except OSError:
            return None, None
        for code in codes:
            meta = self.share_meta(code)
            if meta and meta.get('delete_hash') == key_hash(code, key):
                return code, meta
        return None, None

    def share_meta(self, code):
        path = os.path.join(self.sharedir(code), 'meta.json')
        try:
            with open(path, encoding='utf-8') as f:
                return json.load(f)
        except (OSError, ValueError):
            return None

    def drop_share(self, code):
        meta = self.share_meta(code)
        shutil.rmtree(self.sharedir(code), ignore_errors=True)
        if meta:
            job_id = meta.get('job')
            shares = [s for s in self.shares_of(job_id) if s['code'] != code]
            try:
                self.save_shares(job_id, shares)
            except OSError:
                pass
        log(f'share {code} removed')

    # -- qr ---------------------------------------------------------------
    def qr_png(self, url):
        cached = self.qr_cache.get(url)
        if cached is not None:
            return cached
        try:
            out = subprocess.run([self.cfg.qrencode, '-t', 'PNG', '-s', '8',
                                  '-m', '2', '-o', '-', url],
                                 capture_output=True, timeout=10)
            if out.returncode == 0 and out.stdout.startswith(b'\x89PNG'):
                self.qr_cache[url] = out.stdout
                return out.stdout
        except (OSError, subprocess.TimeoutExpired) as exc:
            log(f'qrencode failed: {exc}')
        self.qr_cache[url] = None
        return None

    # -- worker -----------------------------------------------------------
    def worker_loop(self):
        while True:
            job_id = self.queue.get()
            job = self.get_job(job_id)
            if job is None:
                continue
            try:
                self.run_job(job)
            except Exception as exc:                       # never kill the worker
                log(f'job {job_id} crashed: {exc!r}')
                job['state'] = 'failed'
                job['error'] = 'err.converter'
                job['finished'] = time.time()
                self.save(job)

    def run_job(self, job):
        jobdir = self.jobdir(job['id'])
        job['state'] = 'running'
        job['started'] = time.time()
        self.save(job)
        options = job.get('options') or {}
        args = [sys.executable, WORKER,
                '--converter', self.cfg.converter,
                '--source', os.path.join(jobdir, 'upload', job['name']),
                '--outdir', os.path.join(jobdir, 'out'),
                '--report', os.path.join(jobdir, 'report.json'),
                '--eraser', options.get('eraser', 'auto')]
        if options.get('notes'):
            args.append('--notes')
        if options.get('transformation'):
            args.append('--transformation')
        if options.get('widget_bar'):
            args.append('--widget-bar')
        if options.get('lang'):
            args += ['--lang', options['lang']]
        if options.get('tts_lang'):
            args += ['--tts-lang', options['tts_lang']]

        logpath = os.path.join(jobdir, 'log.txt')
        with open(logpath, 'wb') as logfile:
            proc = subprocess.Popen(args, stdout=logfile, stderr=subprocess.STDOUT,
                                    cwd=jobdir)
            job['pid'] = proc.pid
            self.save(job)
            try:
                code = proc.wait(timeout=self.cfg.timeout_minutes * 60)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
                code = -9

        job['finished'] = time.time()
        report = self.read_report(jobdir)
        if code == -9:
            job['state'] = 'failed'
            job['error'] = 'err.timeout'
        elif code != 0 or not report or not report.get('ok'):
            job['state'] = 'failed'
            job['error'] = 'err.converter'
            job['detail'] = (report or {}).get('error')
        else:
            job['state'] = 'done'
            job['report'] = report.get('report')
            job['seconds'] = report.get('seconds')
            job['converter_version'] = report.get('converter_version')
        self.save(job)
        log(f'job {job["id"]} {job["state"]} in {job.get("seconds")}s')

    @staticmethod
    def read_report(jobdir):
        try:
            with open(os.path.join(jobdir, 'report.json'), encoding='utf-8') as f:
                return json.load(f)
        except (OSError, ValueError):
            return None

    # -- housekeeping -----------------------------------------------------
    def cleanup_loop(self):
        while True:
            time.sleep(600)
            try:
                self.cleanup()
            except Exception as exc:
                log(f'cleanup failed: {exc!r}')

    def cleanup(self):
        """Jobs live retention_hours; permanent shares live forever."""
        limit = time.time() - self.cfg.retention_hours * 3600
        root = os.path.join(self.cfg.data_dir, 'jobs')
        for job_id in os.listdir(root):
            path = os.path.join(root, job_id)
            if not os.path.isdir(path):
                continue
            with self.lock:
                job = self.jobs.get(job_id)
            if job and job['state'] in ('queued', 'running'):
                continue
            try:
                created = os.path.getmtime(path)
            except OSError:
                continue
            if created < limit:
                shutil.rmtree(path, ignore_errors=True)
                with self.lock:
                    self.jobs.pop(job_id, None)
                log(f'job {job_id} removed (older than {self.cfg.retention_hours} h)')
        share_root = os.path.join(self.cfg.data_dir, 'share')
        for code in os.listdir(share_root):
            meta = self.share_meta(code)
            if not meta or meta.get('permanent'):
                continue
            if meta.get('created', 0) < limit:
                self.drop_share(code)


# --------------------------------------------------------------------------
# HTML
# --------------------------------------------------------------------------

def page(app, lang, title, body, refresh=None, show_new=True, show_remove=False):
    """Full page.

    The footer links are placed where they make sense: "convert another file"
    everywhere except on the upload page, "remove share" (the path that asks
    for the delete code) only on the upload page -- on a job page the share is
    removed right there, without a code.
    """
    head_refresh = f'<meta http-equiv="refresh" content="{refresh}">' if refresh else ''
    new_link = f'<a href="/">{esc(app.t(lang, "misc.new"))}</a>' if show_new else ''
    remove_link = (f'<a href="/remove">{esc(app.t(lang, "share.remove"))}</a>'
                   if show_remove else '')
    return f'''<!DOCTYPE html>
<html lang="{lang}">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(title)} &middot; etng2html</title>
<link rel="stylesheet" href="/static/style.css">
{head_refresh}
</head>
<body>
<main>
{body}
</main>
<footer><nav>{new_link}{remove_link}</nav>
<span class="stamp">etng2html {esc(app.converter_version())}</span></footer>
</body>
</html>'''


def lang_options(app, lang, name, selected):
    out = [f'<option value="">{esc(app.t(lang, "opt.auto"))}</option>']
    for code in LANGS:
        sel = ' selected' if code == selected else ''
        out.append(f'<option value="{code}"{sel}>{LANG_NAMES[code]}</option>')
    return f'<select name="{name}">' + ''.join(out) + '</select>'


def index_page(app, lang):
    t = lambda k, **kw: app.t(lang, k, **kw)
    size = app.cfg.max_upload_mb
    body = f'''
<h1>{esc(t('index.title'))}</h1>
<p class="intro">{esc(t('index.intro'))}</p>
<form method="post" action="/convert" enctype="multipart/form-data">
  <label class="file">
    <span>{esc(t('index.file'))}</span>
    <input type="file" name="file" accept=".etng,.etnt" required>
    <small>{esc(t('index.file_hint', size=size))}</small>
  </label>

  <details>
    <summary>{esc(t('index.advanced'))}</summary>
    <p class="hint">{esc(t('index.advanced_hint'))}</p>

    <fieldset>
      <label class="check"><input type="checkbox" name="notes"> {esc(t('opt.notes'))}</label>
      <p class="hint">{esc(t('opt.notes_hint'))}</p>
    </fieldset>

    <fieldset>
      <legend>{esc(t('opt.lang'))}</legend>
      {lang_options(app, lang, 'lang', '')}
      <p class="hint">{esc(t('opt.lang_hint'))}</p>
    </fieldset>

    <fieldset>
      <legend>{esc(t('opt.tts'))}</legend>
      {lang_options(app, lang, 'tts_lang', '')}
      <p class="hint">{esc(t('opt.tts_hint'))}</p>
    </fieldset>

    <fieldset>
      <legend>{esc(t('opt.eraser'))}</legend>
      <select name="eraser">
        <option value="auto" selected>{esc(t('opt.eraser_auto'))}</option>
        <option value="always">{esc(t('opt.eraser_always'))}</option>
        <option value="never">{esc(t('opt.eraser_never'))}</option>
      </select>
      <p class="hint">{esc(t('opt.eraser_hint'))}</p>
    </fieldset>

    <fieldset>
      <label class="check"><input type="checkbox" name="transformation"> {esc(t('opt.transformation'))}</label>
      <p class="hint">{esc(t('opt.transformation_hint'))}</p>
    </fieldset>

    <fieldset>
      <label class="check"><input type="checkbox" name="widget_bar"> {esc(t('opt.widget_bar'))}</label>
      <p class="hint">{esc(t('opt.widget_bar_hint'))}</p>
    </fieldset>
  </details>

  <button type="submit">{esc(t('index.submit'))}</button>
</form>'''
    return page(app, lang, t('index.title'), body, show_new=False, show_remove=True)


def error_page(app, lang, key, **kwargs):
    body = f'''<h1>{esc(app.t(lang, 'error.title'))}</h1>
<p class="error">{esc(app.t(lang, key, **kwargs))}</p>
<p><a class="button" href="/">{esc(app.t(lang, 'misc.back'))}</a></p>'''
    return page(app, lang, app.t(lang, 'error.title'), body)


def notice_block(app, lang, job):
    """One quiet line, and only when something actually went wrong.

    The full report is collapsed further down; a teacher who never opens it
    would otherwise miss that part of the file was not converted.
    """
    t = lambda k, **kw: app.t(lang, k, **kw)
    rep = job.get('report') or {}
    unsupported = len(rep.get('unsupported') or [])
    missing = len(rep.get('missing_images') or [])
    if not unsupported and not missing:
        return ''
    facts = []
    if unsupported:
        facts.append(t('job.notice_unsupported', n=unsupported))
    if missing:
        facts.append(t('job.notice_missing', n=missing))
    joined = ' &middot; '.join(esc(fact) for fact in facts)
    return (f'<p class="notice">{esc(t("job.notice_head"))} '
            f'{joined}. {esc(t("job.notice_tail"))}</p>')


def report_block(app, lang, job):
    """The report: collapsed by default, because the QR code matters more."""
    t = lambda k: app.t(lang, k)
    rep = job.get('report') or {}
    counts = rep.get('counts') or {}
    effects = rep.get('effects') or {}
    objects = sum(v for v in counts.values() if isinstance(v, int))
    unsupported = rep.get('unsupported') or []
    missing = rep.get('missing_images') or []

    rows = [f'<tr><th>{esc(t("job.pages"))}</th><td>{esc(rep.get("pages", 0))}</td></tr>',
            f'<tr><th>{esc(t("job.objects"))}</th><td>{esc(objects)}</td></tr>',
            f'<tr><th>{esc(t("job.effects"))}</th><td>{esc(sum(v for v in effects.values() if isinstance(v, int)))}</td></tr>',
            f'<tr><th>{esc(t("job.format"))}</th><td>{esc(rep.get("version", "?"))}</td></tr>',
            f'<tr><th>{esc(t("job.seconds"))}</th><td>{esc(job.get("seconds", "?"))} s</td></tr>']

    parts = ['<details class="report">',
             f'<summary>{esc(t("job.report"))}</summary>',
             '<table class="report">']
    parts += rows
    parts.append('</table>')

    parts.append(f'<h3>{esc(t("job.unsupported"))}</h3>')
    if unsupported:
        parts.append('<ul class="plain">' + ''.join(
            f'<li>{esc(u)}</li>' for u in unsupported) + '</ul>')
    else:
        parts.append(f'<p class="ok">{esc(t("job.all_converted"))}</p>')

    if missing:
        parts.append(f'<h3>{esc(t("job.missing_images"))}</h3>')
        parts.append('<ul class="plain">' + ''.join(
            f'<li>{esc(m)}</li>' for m in missing) + '</ul>')

    technical = json.dumps(rep, ensure_ascii=False, indent=1, sort_keys=True)
    parts.append(f'<h3>{esc(t("job.technical"))}</h3>')
    parts.append(f'<pre>{esc(technical)}</pre>')
    parts.append(f'<p><a class="button" href="/j/{job["id"]}/log">'
                 f'{esc(t("job.log"))}</a></p>')
    parts.append('</details>')
    return '\n'.join(parts)


def share_block(app, lang, job):
    t = lambda k: app.t(lang, k)
    shares = app.shares_of(job['id'])
    if not shares:
        return f'''<section class="share">
<h2>{esc(t('share.title'))}</h2>
<p class="hint">{esc(t('share.hint'))}</p>
<form method="post" action="/j/{job['id']}/share" class="inline">
  <button type="submit" class="primary">{esc(t('share.button'))}</button>
</form>
</section>'''

    share = shares[0]
    code = share['code']
    url = app.share_url(code)
    qr = app.qr_png(url)
    qr_html = (f'<img class="qr" src="/s/{code}/qr.png" alt="QR">' if qr
               else f'<p class="error">{esc(t("err.qr"))}</p>')
    qr_name = os.path.splitext(job['name'])[0]
    return f'''<section class="share">
<h2>{esc(t('share.title'))}</h2>
<p class="ok">{esc(t('share.exists'))}</p>
<div class="sharegrid">
  <div class="qrbox">
    {qr_html}
    <a class="button" href="/s/{code}/qr.png" download="QR-{esc(qr_name)}.png">{esc(t('share.qr_download'))}</a>
  </div>
  <div>
    <p class="label">{esc(t('share.url'))}</p>
    <p class="url"><a href="{esc(url)}">{esc(urllib.parse.unquote(url))}</a></p>
    <div class="codes">
      <p><span class="label">{esc(t('share.key'))}</span> <code>{esc(share['key'])}</code></p>
      <p class="warn">{esc(t('share.key_warn'))}</p>
    </div>
    <form method="post" action="/j/{job['id']}/unshare" class="inline">
      <button type="submit">{esc(t('share.remove_this'))}</button>
    </form>
  </div>
</div>
</section>'''


def job_page(app, lang, job):
    t = lambda k: app.t(lang, k)
    state = job['state']
    if state == 'queued':
        pos = app.queue.position(job['id']) or 1
        status = f'<p class="state queued">{esc(t("job.queued").format(pos=pos))}</p>'
        refresh = 3
    elif state == 'running':
        status = f'<p class="state running">{esc(t("job.running"))}</p>'
        refresh = 3
    elif state == 'done':
        status = f'<p class="state done">{esc(t("job.done"))}</p>'
        refresh = None
    else:
        status = (f'<p class="state failed">{esc(t("job.failed"))}</p>'
                  f'<p class="error">{esc(app.t(lang, job.get("error") or "err.converter"))}</p>')
        refresh = None

    body = [f'<h1>{esc(job["name"])}</h1>',
            f'<p class="jobid">{esc(t("job.title"))} <code>{esc(job["id"])}</code></p>',
            status]

    if state == 'done':
        notice = notice_block(app, lang, job)
        if notice:
            body.append(notice)
        body.append(f'<p><a class="button primary" href="/j/{job["id"]}/download">'
                    f'{esc(t("job.download"))}</a></p>')
        body.append(share_block(app, lang, job))
        body.append(report_block(app, lang, job))
    elif state == 'failed':
        body.append(f'<p><a class="button" href="/j/{job["id"]}/log">{esc(t("job.log"))}</a></p>')

    return page(app, lang, t('job.title'), '\n'.join(body), refresh=refresh)


def remove_page(app, lang, message=None):
    t = lambda k: app.t(lang, k)
    body = f'''<h1>{esc(t('remove.title'))}</h1>
<p class="intro">{esc(t('remove.intro'))}</p>
{f'<p class="error">{esc(message)}</p>' if message else ''}
<form method="post" action="/remove">
  <label class="field"><span>{esc(t('remove.key'))}</span>
    <input type="text" name="key" required autocapitalize="off" autocomplete="off"></label>
  <button type="submit">{esc(t('remove.submit'))}</button>
</form>'''
    return page(app, lang, t('remove.title'), body)


def confirm_page(app, lang, meta, action, hidden=''):
    """Confirmation before a share is gone for good.

    Two ways lead here: the delete code (later, from any device) and the job
    page itself (right now, no code needed -- the job address is the secret).
    """
    t = lambda k, **kw: app.t(lang, k, **kw)
    when = time.strftime('%d.%m.%Y', time.localtime(meta.get('created', 0)))
    body = f'''<h1>{esc(t('remove.confirm_title'))}</h1>
<p>{esc(t('remove.confirm', name=meta.get('name', '?'), date=when))}</p>
<form method="post" action="{esc(action)}">{hidden}
  <button type="submit" class="danger">{esc(t('remove.confirm_button'))}</button>
</form>
<p><a class="button" href="/">{esc(t('misc.back'))}</a></p>'''
    return page(app, lang, t('remove.confirm_title'), body)


def done_page(app, lang, text):
    body = f'''<h1>{esc(text)}</h1>
<p><a class="button" href="/">{esc(app.t(lang, 'misc.new'))}</a></p>'''
    return page(app, lang, text, body)


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    server_version = 'etng2html-web'
    protocol_version = 'HTTP/1.1'

    @property
    def app(self):
        return self.server.app

    def log_message(self, fmt, *args):
        log(f'{self.address_string()} {fmt % args}')

    # -- responses --------------------------------------------------------
    def send_body(self, status, body, ctype='text/html; charset=utf-8', extra=None):
        if isinstance(body, str):
            body = body.encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Cache-Control', 'no-store')
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(body)

    def send_file(self, path, ctype, download_name=None, inline_name=None):
        try:
            with open(path, 'rb') as f:
                data = f.read()
        except OSError:
            return self.error_page('err.not_found', 404)
        extra = {}
        name = download_name or inline_name
        if name:
            disposition = 'attachment' if download_name else 'inline'
            ascii_name = ascii_fallback(name).replace('"', '')
            extra['Content-Disposition'] = (
                f'{disposition}; filename="{ascii_name}"; '
                f"filename*=UTF-8''{urllib.parse.quote(name)}")
        self.send_body(200, data, ctype, extra)

    def lang(self):
        return pick_lang(self.headers.get('Accept-Language'))

    def error_page(self, key, status=400, **kwargs):
        lang = self.lang()
        self.send_body(status, error_page(self.app, lang, key, **kwargs))

    def redirect(self, target):
        self.send_body(303, '', extra={'Location': target})

    # -- routing ----------------------------------------------------------
    def do_GET(self):
        self.route('GET')

    def do_POST(self):
        self.route('POST')

    def route(self, method):
        parsed = urllib.parse.urlsplit(self.path)
        path = urllib.parse.unquote(parsed.path)
        app = self.app

        try:
            if path == '/static/style.css' and method == 'GET':
                return self.send_file(os.path.join(HERE, 'static', 'style.css'),
                                      'text/css; charset=utf-8')
            if path == '/' and method == 'GET':
                return self.send_body(200, index_page(app, self.lang()))

            m = re.fullmatch(r'/j/([0-9a-f]{16})', path)
            if m and method == 'GET':
                job = app.get_job(m.group(1))
                if not job:
                    return self.error_page('err.not_found', 404)
                return self.send_body(200, job_page(app, self.lang(), job))

            m = re.fullmatch(r'/j/([0-9a-f]{16})/download', path)
            if m and method == 'GET':
                job = app.get_job(m.group(1))
                if not job or job['state'] != 'done':
                    return self.error_page('err.not_found', 404)
                name = output_name(job['name'])
                return self.send_file(os.path.join(app.jobdir(job['id']), 'out', 'index.html'),
                                      'text/html; charset=utf-8', name)

            m = re.fullmatch(r'/j/([0-9a-f]{16})/log', path)
            if m and method == 'GET':
                job = app.get_job(m.group(1))
                if not job:
                    return self.error_page('err.not_found', 404)
                logpath = os.path.join(app.jobdir(job['id']), 'log.txt')
                try:
                    with open(logpath, 'rb') as f:
                        data = f.read()
                except OSError:
                    data = b'(no output)'
                return self.send_body(200, data, 'text/plain; charset=utf-8')

            m = re.fullmatch(r'/j/([0-9a-f]{16})/share', path)
            if m and method == 'POST':
                job = app.get_job(m.group(1))
                if not job or job['state'] != 'done':
                    return self.error_page('err.not_found', 404)
                app.create_share(job)
                return self.redirect(f'/j/{job["id"]}')

            # removing from the job page needs no code: whoever holds the job
            # address created it. The delete code is for later, from anywhere.
            m = re.fullmatch(r'/j/([0-9a-f]{16})/unshare', path)
            if m and method == 'POST':
                job = app.get_job(m.group(1))
                shares = app.shares_of(job['id']) if job else []
                meta = app.share_meta(shares[0]['code']) if shares else None
                if not meta:
                    return self.error_page('err.not_found', 404)
                return self.send_body(200, confirm_page(
                    app, self.lang(), meta, f'/j/{job["id"]}/unshare/do'))

            m = re.fullmatch(r'/j/([0-9a-f]{16})/unshare/do', path)
            if m and method == 'POST':
                job = app.get_job(m.group(1))
                if not job:
                    return self.error_page('err.not_found', 404)
                shares = app.shares_of(job['id'])
                if shares:
                    app.drop_share(shares[0]['code'])
                return self.redirect(f'/j/{job["id"]}')

            m = re.fullmatch(r'/s/([a-z0-9]{10})/qr\.png', path)
            if m and method == 'GET':
                meta = app.share_meta(m.group(1))
                if not meta:
                    return self.error_page('err.not_found', 404)
                png = app.qr_png(app.share_url(meta['code']))
                if not png:
                    return self.error_page('err.qr', 503)
                return self.send_body(200, png, 'image/png')

            # the short form is what the QR code carries; the old form with
            # the file name after it keeps working, so no link goes dead
            m = re.fullmatch(r'/s/([a-z0-9]{10})(?:/[^/]*)?', path)
            if m and method == 'GET':
                meta = app.share_meta(m.group(1))
                if not meta:
                    return self.error_page('err.not_found', 404)
                return self.send_file(os.path.join(app.sharedir(m.group(1)), 'index.html'),
                                      'text/html; charset=utf-8',
                                      inline_name=output_name(meta['name']))

            if path == '/remove' and method == 'GET':
                return self.send_body(200, remove_page(app, self.lang()))

            if path == '/remove' and method == 'POST':
                return self.handle_remove_check()

            if path == '/remove/do' and method == 'POST':
                return self.handle_remove_do()

            if path == '/convert' and method == 'POST':
                return self.handle_upload()

            return self.error_page('err.not_found', 404)
        except BrokenPipeError:
            pass
        except Exception as exc:
            log(f'error on {method} {path}: {exc!r}')
            try:
                self.error_page('err.internal', 500)
            except Exception:
                pass

    # -- handlers ---------------------------------------------------------
    def handle_upload(self):
        app = self.app
        ctype = self.headers.get('Content-Type', '')
        if 'multipart/form-data' not in ctype:
            return self.error_page('err.no_file')
        m = re.search(r'boundary="?([^";]+)"?', ctype)
        if not m:
            return self.error_page('err.no_file')
        try:
            length = int(self.headers.get('Content-Length') or 0)
        except ValueError:
            return self.error_page('err.no_file')

        cap = app.cfg.max_upload_mb * 1024 * 1024
        if length > cap + 64 * 1024:            # multipart overhead
            return self.error_page('err.size', 413, size=app.cfg.max_upload_mb)
        if length <= 0:
            return self.error_page('err.no_file')

        body = self.rfile.read(length)
        fields, files = parse_multipart(body, m.group(1).encode('latin-1'))
        del body

        if 'file' not in files:
            return self.error_page('err.no_file')
        filename, data = files['file']
        if not filename:
            return self.error_page('err.no_file')

        name = sanitize_name(filename)
        if os.path.splitext(name)[1] not in ('.etng', '.etnt'):
            return self.error_page('err.ext')
        if len(data) > cap:
            return self.error_page('err.size', 413, size=app.cfg.max_upload_mb)

        options = {
            'notes': 'notes' in fields,
            'transformation': 'transformation' in fields,
            'widget_bar': 'widget_bar' in fields,
            'eraser': fields.get('eraser') if fields.get('eraser') in ('auto', 'always', 'never') else 'auto',
            'lang': fields.get('lang') if fields.get('lang') in LANGS else None,
            'tts_lang': fields.get('tts_lang') if fields.get('tts_lang') in LANGS else None,
        }

        with app.lock:
            active = sum(1 for j in app.jobs.values() if j['state'] in ('queued', 'running'))
        if active >= app.cfg.max_queue + app.cfg.max_parallel:
            return self.error_page('err.busy', 503)

        # write first, check the file on disk, only then create the job
        tmpdir = os.path.join(app.cfg.data_dir, 'tmp', secrets.token_hex(8))
        os.makedirs(tmpdir, exist_ok=True)
        target = os.path.join(tmpdir, name)
        with open(target, 'wb') as f:
            f.write(data)
        size = len(data)
        del data

        problem = check_easiteach(target, size, app.cfg)
        if problem:
            shutil.rmtree(tmpdir, ignore_errors=True)
            return self.error_page(problem, 400, size=app.cfg.max_upload_mb)

        job = app.new_job(name, size, options)
        os.replace(target, os.path.join(app.jobdir(job['id']), 'upload', name))
        shutil.rmtree(tmpdir, ignore_errors=True)
        app.queue.put(job['id'])
        log(f'job {job["id"]} queued: {name} ({size} bytes)')
        self.redirect(f'/j/{job["id"]}')

    def read_form(self):
        """Read a small urlencoded body; an oversized one closes the connection."""
        try:
            length = int(self.headers.get('Content-Length') or 0)
        except ValueError:
            return {}
        if length <= 0:
            return {}
        if length > 64 * 1024:
            self.close_connection = True
            return {}
        return urllib.parse.parse_qs(self.rfile.read(length).decode('utf-8', 'replace'))

    def penalty_active(self, ip):
        """Brake only after repeated failures -- a typo must not block anyone."""
        count, until = self.app.penalty.get(ip, (0, 0))
        return until > time.time()

    def note_failure(self, ip):
        count, _ = self.app.penalty.get(ip, (0, 0))
        count += 1
        until = time.time() + 2.0 if count >= 3 else 0
        self.app.penalty[ip] = (count, until)

    def reset_failures(self, ip):
        self.app.penalty.pop(ip, None)

    def handle_remove_check(self):
        app = self.app
        ip = self.address_string()
        if self.penalty_active(ip):
            return self.send_body(200, remove_page(app, self.lang(),
                                                   app.t(self.lang(), 'remove.wait')))
        fields = self.read_form()
        key = (fields.get('key') or [''])[0].strip().lower()
        code, meta = app.find_share_by_key(key)
        if not meta:
            self.note_failure(ip)
            return self.send_body(200, remove_page(app, self.lang(),
                                                   app.t(self.lang(), 'remove.bad')))
        self.reset_failures(ip)
        hidden = f'<input type="hidden" name="key" value="{esc(key)}">'
        return self.send_body(200, confirm_page(app, self.lang(), meta, '/remove/do', hidden))

    def handle_remove_do(self):
        app = self.app
        ip = self.address_string()
        fields = self.read_form()
        key = (fields.get('key') or [''])[0].strip().lower()
        code, meta = app.find_share_by_key(key)
        if not meta:
            self.note_failure(ip)
            return self.send_body(403, remove_page(app, self.lang(),
                                                   app.t(self.lang(), 'remove.bad')))
        self.reset_failures(ip)
        app.drop_share(code)
        return self.send_body(200, done_page(app, self.lang(),
                                             app.t(self.lang(), 'remove.done')))


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, app):
        self.app = app
        super().__init__(address, Handler)


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--config', default=os.path.join(HERE, 'config.ini'))
    a = ap.parse_args()

    cfg = Settings(a.config)
    if not os.path.isfile(cfg.converter):
        log(f'warning: converter not found at {cfg.converter}')

    app = App(cfg)
    for i in range(cfg.max_parallel):
        threading.Thread(target=app.worker_loop, daemon=True, name=f'worker{i}').start()
    threading.Thread(target=app.cleanup_loop, daemon=True, name='cleanup').start()
    app.cleanup()

    server = Server((cfg.host, cfg.port), app)
    log(f'etng2html-web on {app.base} (port {cfg.port}), '
        f'{cfg.max_parallel} worker, data {cfg.data_dir}')
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == '__main__':
    main()
