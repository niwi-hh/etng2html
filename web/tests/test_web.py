#!/usr/bin/env python3
"""Tests for etng2html-web. Standard library only.

    python3 tests/test_web.py

The suite starts a real server on a free port with a throw-away data
directory and talks to it over HTTP. A real .etng is needed for the
end-to-end case; following the project rule "not present is never a
failure", that case is skipped when no sample file is reachable.
"""
import io
import json
import os
import re
import socket
import struct
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
WEB = os.path.dirname(HERE)


def find_sample():
    """A real .etng for the end-to-end case, from anywhere.

    $ETNG2HTML_SAMPLE wins; otherwise any .etng in the repository's
    tests/material (not published). No path is hard-coded: the test must not
    point at anyone's private files.
    """
    env = os.environ.get('ETNG2HTML_SAMPLE')
    if env and os.path.isfile(env):
        return env
    root = os.path.join(os.path.dirname(WEB), 'tests', 'material')
    if os.path.isdir(root):
        for name in sorted(os.listdir(root)):
            if name.endswith(('.etng', '.etnt')):
                return os.path.join(root, name)
    return None


SAMPLE = find_sample()

sys.path.insert(0, WEB)
import server  # noqa: E402

def png_1px():
    """A valid 1x1 PNG, so the QR route can be tested without qrencode."""
    def chunk(tag, data):
        return (struct.pack('>I', len(data)) + tag + data
                + struct.pack('>I', zlib.crc32(tag + data) & 0xffffffff))
    ihdr = struct.pack('>IIBBBBB', 1, 1, 8, 2, 0, 0, 0)
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', ihdr)
            + chunk(b'IDAT', zlib.compress(b'\x00\x00\x00\x00'))
            + chunk(b'IEND', b''))


PNG_1PX = png_1px()


def free_port():
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


def multipart(fields, files, boundary='----etng2htmltest'):
    out = io.BytesIO()
    for name, value in fields.items():
        out.write(f'--{boundary}\r\nContent-Disposition: form-data; '
                  f'name="{name}"\r\n\r\n{value}\r\n'.encode())
    for name, (filename, data) in files.items():
        out.write(f'--{boundary}\r\nContent-Disposition: form-data; '
                  f'name="{name}"; filename="{filename}"\r\n'
                  f'Content-Type: application/octet-stream\r\n\r\n'.encode())
        out.write(data)
        out.write(b'\r\n')
    out.write(f'--{boundary}--\r\n'.encode())
    return out.getvalue(), f'multipart/form-data; boundary={boundary}'


class ParserTest(unittest.TestCase):
    """The multipart parser is the one piece that touches raw bytes."""

    def test_fields_and_file(self):
        body, ctype = multipart({'eraser': 'never', 'notes': 'on'},
                                {'file': ('Test.etng', b'PK\x03\x04hallo')})
        boundary = ctype.split('boundary=')[1].encode()
        fields, files = server.parse_multipart(body, boundary)
        self.assertEqual(fields, {'eraser': 'never', 'notes': 'on'})
        self.assertEqual(files['file'][0], 'Test.etng')
        self.assertEqual(files['file'][1], b'PK\x03\x04hallo')

    def test_utf8_file_name_in_header(self):
        body, ctype = multipart({}, {'file': ('Wendeblättchen.etng', b'PK\x03\x04x')})
        fields, files = server.parse_multipart(body, ctype.split('boundary=')[1].encode())
        self.assertEqual(files['file'][0], 'Wendeblättchen.etng')

    def test_large_payload_survives_chunk_sizes(self):
        # a payload bigger than any plausible read buffer, with CRLFs inside
        blob = (b'PK\x03\x04' + bytes(range(256)) * 700)[:180000]
        body, ctype = multipart({}, {'file': ('Gross.etng', blob)})
        fields, files = server.parse_multipart(body, ctype.split('boundary=')[1].encode())
        self.assertEqual(files['file'][1], blob)


class NameTest(unittest.TestCase):
    def test_sanitize(self):
        self.assertEqual(server.sanitize_name('../../etc/passwd.etng'), 'passwd.etng')
        # umlauts stay: a German teacher expects Wendeblättchen, not Wendeblattchen
        self.assertEqual(server.sanitize_name('Böse Datei (1).ETNG'), 'Böse_Datei_1.etng')
        self.assertEqual(server.sanitize_name('Wendeblättchen.etng'), 'Wendeblättchen.etng')
        self.assertEqual(server.sanitize_name('...'), 'datei')
        self.assertEqual(server.sanitize_name('a' * 200 + '.etng')[:10], 'a' * 10)
        self.assertNotIn('/', server.sanitize_name('a/b/c.etng'))
        self.assertNotIn('..', server.sanitize_name('..\\..\\x.etng'))

    def test_codes(self):
        codes = {server.new_code() for _ in range(50)}
        self.assertEqual(len(codes), 50)
        for code in codes:
            self.assertEqual(len(code), server.CODE_LEN)
            self.assertTrue(set(code) <= set(server.ALPHABET))

    def test_key_hash_is_bound_to_the_share(self):
        a = server.key_hash('abcdefghjk', 'mnopqrstuv')
        b = server.key_hash('abcdefghjk', 'mnopqrstuv')
        c = server.key_hash('abcdefghjk', 'mnopqrstuw')
        self.assertEqual(a, b)
        self.assertNotEqual(a, c)


class LiveTest(unittest.TestCase):
    """Start the server once, then drive it over HTTP."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix='etng2html-web-test-')
        bin_dir = os.path.join(cls.tmp, 'bin')
        os.makedirs(bin_dir)
        # Use the real qrencode when the machine has one -- that exercises the
        # real path. Otherwise a stand-in, so the test also runs without it.
        import shutil
        real_qr = shutil.which('qrencode')
        if real_qr:
            fake_qr = real_qr
        else:
            fake_qr = os.path.join(bin_dir, 'qrencode')
            with open(fake_qr, 'w') as f:
                f.write('#!/usr/bin/env python3\nimport sys\n'
                        f'sys.stdout.buffer.write(bytes.fromhex("{PNG_1PX.hex()}"))\n')
            os.chmod(fake_qr, 0o755)

        cls.port = free_port()
        config = os.path.join(cls.tmp, 'config.ini')
        with open(config, 'w') as f:
            f.write(f'''[server]
host = 127.0.0.1
port = {cls.port}

[paths]
converter = /opt/etng2html/etng2html.py
data_dir = {os.path.join(cls.tmp, 'data')}
qrencode = {fake_qr}

[limits]
max_upload_mb = 60
max_parallel = 1
max_queue = 4
timeout_minutes = 5
retention_hours = 24
''')
        # output to a file: a full pipe buffer would block the server
        cls.logfile = open(os.path.join(cls.tmp, 'server.log'), 'wb')
        cls.proc = subprocess.Popen([sys.executable, os.path.join(WEB, 'server.py'),
                                     '--config', config],
                                    stdout=cls.logfile, stderr=subprocess.STDOUT)
        cls.base = f'http://127.0.0.1:{cls.port}'
        for _ in range(100):
            try:
                urllib.request.urlopen(cls.base + '/', timeout=1).read()
                return
            except (urllib.error.URLError, ConnectionError):
                time.sleep(0.1)
        raise RuntimeError('server did not start')

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        try:
            cls.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            cls.proc.kill()
        cls.logfile.close()
        import shutil
        shutil.rmtree(cls.tmp, ignore_errors=True)

    # -- helpers ---------------------------------------------------------
    def get(self, path, lang='de'):
        req = urllib.request.Request(self.base + path, headers={'Accept-Language': lang})
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, r.read(), r.headers

    def post(self, path, body, ctype, lang='de'):
        req = urllib.request.Request(self.base + path, data=body,
                                     headers={'Content-Type': ctype,
                                              'Accept-Language': lang})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.status, r.read(), r.headers
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read(), exc.headers

    def upload(self, filename, data, fields=None):
        body, ctype = multipart(fields or {}, {'file': (filename, data)})
        return self.post('/convert', body, ctype)

    # -- tests -----------------------------------------------------------
    def test_index_in_all_languages(self):
        for lang, needle in (('de', 'Erweiterte Optionen'), ('en', 'Advanced options'),
                             ('fr', 'Options avancées'), ('es', 'Opciones avanzadas')):
            status, body, _ = self.get('/', lang)
            self.assertEqual(status, 200)
            self.assertIn(needle, body.decode('utf-8'))

    def test_unknown_language_falls_back_to_english(self):
        status, body, _ = self.get('/', 'it')
        self.assertIn('Advanced options', body.decode('utf-8'))

    def test_rejects_renamed_text_file(self):
        status, body, _ = self.upload('harmlos.etng', b'Das ist kein ZIP')
        text = body.decode('utf-8')
        self.assertEqual(status, 400)
        self.assertIn('kein gültiges Archiv', text)

    def test_rejects_zip_without_content_xml(self):
        import zipfile
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w') as z:
            z.writestr('harmlos.txt', 'nur ein Text')
        status, body, _ = self.upload('leer.etng', buf.getvalue())
        self.assertEqual(status, 400)
        self.assertIn('content.xml', body.decode('utf-8'))

    def test_rejects_wrong_extension(self):
        status, body, _ = self.upload('Bild.png', b'PK\x03\x04egal')
        self.assertEqual(status, 400)
        self.assertIn('Nur .etng', body.decode('utf-8'))

    def test_no_listing_of_jobs(self):
        for path in ('/j/', '/s/', '/j', '/share/'):
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                self.get(path)
            self.assertEqual(ctx.exception.code, 404)

    def test_end_to_end(self):
        if not SAMPLE:
            self.skipTest('no sample .etng -- set ETNG2HTML_SAMPLE')
        with open(SAMPLE, 'rb') as f:
            data = f.read()
        status, body, headers = self.upload('Probe.etng', data,
                                            {'eraser': 'never'})
        self.assertEqual(status, 200)          # urllib follows the 303
        html = body.decode('utf-8')
        job = re.search(r'<code>([0-9a-f]{16})</code>', html)
        self.assertIsNotNone(job, 'job id not found on the page')
        job_id = job.group(1)

        deadline = time.time() + 120
        while time.time() < deadline:
            _, page, _ = self.get(f'/j/{job_id}')
            text = page.decode('utf-8')
            if 'state done' in text or 'state failed' in text:
                break
            time.sleep(0.3)
        self.assertIn('state done', text, text[:800])
        self.assertIn('Nicht übernommen', text)
        self.assertIn('nichts', text.lower())

        status, page, _ = self.get(f'/j/{job_id}')
        technical = re.search(r'<pre>(.*?)</pre>', page.decode('utf-8'), re.S)
        self.assertIsNotNone(technical)
        report = json.loads(server.html.unescape(technical.group(1)))
        self.assertGreaterEqual(report['pages'], 1, 'sample converted to no page')
        self.assertNotIn('_base', report, 'internal keys must not reach the page')

        status, html_file, headers = self.get(f'/j/{job_id}/download')
        self.assertEqual(status, 200)
        self.assertTrue(html_file.startswith(b'<!DOCTYPE html'))
        self.assertIn('attachment', headers.get('Content-Disposition', ''))
        self.assertIn('v1.', html_file.decode('utf-8', 'replace')[:4000])

        # share
        status, _, _ = self.post(f'/j/{job_id}/share', b'', 'text/plain')
        self.assertEqual(status, 200)
        _, page, _ = self.get(f'/j/{job_id}')
        text = page.decode('utf-8')
        self.assertIn('Löschcode', text)
        # only the delete code belongs on the page; the share code is the URL
        codes = re.findall(r'<code>([a-z0-9]{10})</code>', text)
        self.assertEqual(len(codes), 1, f'only the delete code belongs here, got {codes}')
        delete_key = codes[0]
        share_code = re.search(r'/s/([a-z0-9]{10})', text).group(1)
        self.assertIn('download="QR-', text)

        status, shared, headers = self.get(f'/s/{share_code}')
        self.assertEqual(status, 200)
        self.assertTrue(shared.startswith(b'<!DOCTYPE html'))
        # the name still reaches the browser, although the address is short
        disposition = headers.get('Content-Disposition', '')
        self.assertIn('inline', disposition)
        self.assertIn('Probe', disposition)
        # the long form with the name after the code keeps working
        status, _, _ = self.get(f'/s/{share_code}/Wendeblattchen.html')
        self.assertEqual(status, 200)

        status, png, headers = self.get(f'/s/{share_code}/qr.png')
        self.assertEqual(status, 200)
        self.assertEqual(headers.get('Content-Type'), 'image/png')
        self.assertTrue(png.startswith(b'\x89PNG'))

        # the QR code must carry exactly the address shown on the page
        import shutil
        if shutil.which('zbarimg'):
            qr_path = os.path.join(self.tmp, 'qr.png')
            with open(qr_path, 'wb') as f:
                f.write(png)
            decoded = subprocess.run(['zbarimg', '--quiet', '--raw', qr_path],
                                     capture_output=True, text=True).stdout.strip()
            shown = re.search(r'href="(http://[^"]+)"', text).group(1)
            self.assertEqual(urllib.parse.unquote(decoded),
                             urllib.parse.unquote(shown),
                             'QR code and page address differ')

        # a wrong delete code is refused
        status, page, _ = self.post('/remove', b'key=aaaaaaaaaa',
                                    'application/x-www-form-urlencoded')
        self.assertIn('stimmt nicht', page.decode('utf-8'))
        # the delete code alone reaches the confirmation (no share code needed)
        status, page, _ = self.post('/remove', b'key=' + delete_key.encode(),
                                    'application/x-www-form-urlencoded')
        self.assertIn('Wirklich löschen', page.decode('utf-8'))
        self.assertIn('Probe.etng', page.decode('utf-8'))
        status, page, _ = self.post('/remove/do', b'key=' + delete_key.encode(),
                                    'application/x-www-form-urlencoded')
        self.assertIn('wurde gelöscht', page.decode('utf-8'))
        for gone in (f'/s/{share_code}', f'/s/{share_code}/x.html'):
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                self.get(gone)
            self.assertEqual(ctx.exception.code, 404)

        # second path: from the job page itself, without any code
        status, page, _ = self.post(f'/j/{job_id}/share', b'', 'text/plain')
        self.assertIn('Dauerhaft teilen', page.decode('utf-8'))
        status, page, _ = self.post(f'/j/{job_id}/unshare', b'', 'text/plain')
        self.assertIn('Wirklich löschen', page.decode('utf-8'))
        status, page, _ = self.post(f'/j/{job_id}/unshare/do', b'', 'text/plain')
        text2 = page.decode('utf-8')
        self.assertIn('Dauerhaft teilen', text2, 'the job page offers sharing again')
        self.assertNotIn('Löschcode', text2)

    def test_remove_brake_after_three_failures(self):
        """Three wrong attempts in a row block for a moment, one typo does not."""
        for _ in range(3):
            status, page, _ = self.post('/remove', b'key=bbbbbbbbbb',
                                        'application/x-www-form-urlencoded')
            self.assertIn('stimmt nicht', page.decode('utf-8'))
        status, page, _ = self.post('/remove', b'key=bbbbbbbbbb',
                                    'application/x-www-form-urlencoded')
        self.assertIn('Zu viele Fehlversuche', page.decode('utf-8'))

    def test_report_keys_are_english(self):
        """The converter's report vocabulary must stay English (v1.37)."""
        if not SAMPLE:
            self.skipTest('no sample .etng -- set ETNG2HTML_SAMPLE')
        with open(SAMPLE, 'rb') as f:
            data = f.read()
        status, body, headers = self.upload('Zweite.etng', data)
        text = body.decode('utf-8')
        job_id = re.search(r'<code>([0-9a-f]{16})</code>', text).group(1)
        deadline = time.time() + 120
        while time.time() < deadline:
            _, page, _ = self.get(f'/j/{job_id}')
            if 'state done' in page.decode('utf-8') or 'state failed' in page.decode('utf-8'):
                break
            time.sleep(0.3)
        technical = re.search(r'<pre>(.*?)</pre>', page.decode('utf-8'), re.S)
        report = json.loads(server.html.unescape(technical.group(1)))
        for key in report:
            self.assertRegex(key, r'^[a-z][a-z0-9_]*$', f'not an english key: {key}')


if __name__ == '__main__':
    unittest.main(verbosity=2)
