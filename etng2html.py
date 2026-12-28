#!/usr/bin/env python3
"""
etng2html -- Easiteach Next Generation (.etng)  ->  one HTML file.

Structure of the file: ZIP with content.xml + resources/<guid>/<file> + thumbnails/.

The script is built as a tiny library so that each new sample file needs only
small additions:

    SHAPES   registry: XML tag -> drawing function
    GLYPHS   data table for shapes that carry NO geometry in the XML
    FLOW     WPF FlowDocument (XAML) -> HTML
    Effects  click effects as data attributes (+ a little JavaScript)
    Lock     LockStateValue -> drag behaviour (JS)

Usage:
    python3 etng2html.py file.etng -o out/ [--external]
"""
import argparse
import base64
import json
import html
import io
import math
import os
import re
import sys
import struct
import urllib.parse
import zipfile
import zlib
import xml.etree.ElementTree as ET

XAML = '{http://schemas.microsoft.com/winfx/2006/xaml/presentation}'
SVGNS = 'http://www.w3.org/2000/svg'


class EtngZip(zipfile.ZipFile):
    """ZipFile for Easiteach archives, including the broken ones.

    Easiteach appends a new content.xml without rewriting the central
    directory: the directory still points at the OLD entry, so zipfile
    either raises BadZipFile (CRC) or silently returns stale text. When
    the entry from the directory does not verify, the archive is read by
    walking the local headers instead; later entries win.
    """

    def __init__(self, path, *args, **kwargs):
        super().__init__(path, *args, **kwargs)
        self._salvaged = None
        try:
            info = self.getinfo('content.xml')
            ok = len(self.read('content.xml')) == info.file_size
        except (zipfile.BadZipFile, KeyError, OSError, zlib.error):
            ok = False
        if not ok:
            self._salvaged = _etng_salvage(path)

    def open(self, name, mode='r', pwd=None, *, force_zip64=False):
        fp = super().open(name, mode, pwd, force_zip64=force_zip64)
        if mode == 'r':
            fp._expected_crc = None     # Easiteach stores a wrong CRC
        return fp

    def read(self, name, pwd=None):
        if self._salvaged is not None:
            if name not in self._salvaged:
                raise KeyError(name)
            return self._salvaged[name]
        return super().read(name, pwd)

    def namelist(self):
        if self._salvaged is not None:
            return list(self._salvaged)
        return super().namelist()


def _etng_salvage(path):
    """name -> bytes of an archive whose central directory is stale."""
    with open(path, 'rb') as fh:
        blob = fh.read()
    out, pos = {}, 0
    while True:
        pos = blob.find(b'PK\x03\x04', pos)
        if pos < 0:
            break
        (_ver, _flags, method, _t, _d, _crc, csize, _usize,
         nlen, elen) = struct.unpack('<HHHHHIIIHH', blob[pos + 4:pos + 30])
        start = pos + 30 + nlen + elen
        name = blob[pos + 30:pos + 30 + nlen].decode('utf-8', 'replace')
        raw = None
        if csize:
            part = blob[start:start + csize]
            try:
                raw = zlib.decompress(part, -15) if method == 8 else part
            except zlib.error:
                raw = None
        pos += 4
        if raw is None:
            continue
        out[name] = raw
        pos = start + csize
    return out
# "no target" in <Target>: all zeros. Applies to effects, ShowHide and
# ObjectOrder alike -- empty means "the object itself".
NULLGUID = '00000000-0000-0000-0000-000000000000'

# ===================================================================== numbers
def num(v, default=0.0):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def points(s):
    """'x1,y1,x2,y2,...' -> [(x1,y1),(x2,y2)]"""
    v = [float(x) for x in (s or '').replace(';', ',').split(',') if x.strip()]
    return [(v[i], v[i + 1]) for i in range(0, len(v) - 1, 2)]


def wpf_color(c):
    """#AARRGGBB (alpha first!) -> '#RRGGBB' or rgba()"""
    if not c or not c.startswith('#') or len(c) not in (7, 9):
        return c or 'none'
    c = c[1:]
    if len(c) == 6:
        c = 'FF' + c
    a, r, g, b = (int(c[i:i + 2], 16) for i in (0, 2, 4, 6))
    if a == 255:
        return f'#{r:02X}{g:02X}{b:02X}'
    if a == 0:
        return 'none'
    return f'rgba({r},{g},{b},{a / 255:.3f})'


def text_color(c):
    """Text colour for `color:` -- alpha 00 becomes TRANSPARENT, not 'none'.

    `color:none` is invalid CSS: the browser drops the WHOLE rule and the text
    inherits the page colour (#eee) -- pale ghost numbers over the black numbers
    of the row images (v0.38). 'none' stays correct for fill/stroke/border.
    Transparent text stays clickable (layout and hit area unchanged)."""
    f = wpf_color(c)
    return 'transparent' if f == 'none' else f


def file_url(p):
    """Windows path from a file reference -> file:/// URL.

    `P:\\Musik\\Album\\Track 3.mp3` -> `file:///P:/Musik/Album/Track%203.mp3`.
    Such references (<PlayAudio URL=...>) point at files OUTSIDE the .etng --
    in a sample file at the publisher's teacher CD. The converter takes the
    reference over as if it were present: whether the path exists on the
    target machine is a question of the workplace, not of the conversion. If
    the path is missing entirely or is relative, there is no reference (and a
    report entry)."""
    s = (p or '').strip().replace('\\', '/')
    if re.match(r'^[A-Za-z]:/', s):
        s = 'file:///' + s
    elif s.startswith('//'):
        s = 'file:' + s
    if not re.match(r'^[A-Za-z][A-Za-z0-9+.-]*:', s):
        return ''
    return urllib.parse.quote(s, safe=":/?#[]@!$&'()*+,;=%~-._")


def externes_audio(path, report):
    """Fetch an audio file for a reference OUTSIDE the .etng.

    Default is EMBED: everything in one file.
    Search order: the path itself, the same file name next to the .etng, the
    same file name one level below. Not found -> None, then the reference
    stays (and the report warns). Return: (data URL, found path)."""
    name = (path or '').replace('\\', '/').split('/')[-1].strip()
    if not name:
        return None
    basis = report.get('_base') or '.'
    kandidaten = [path, os.path.join(basis, name)]
    try:
        unter = [os.path.join(basis, d, name) for d in sorted(os.listdir(basis))]
    except OSError:
        unter = []
    for k in kandidaten + [u for u in unter if os.path.isfile(u)]:
        if k and os.path.isfile(k):
            with open(k, 'rb') as f:
                data = f.read()
            ext = snifftype(data) or name.rsplit('.', 1)[-1].lower()
            mime = Assets.AUDIO_MIME.get(ext, 'application/octet-stream')
            return ('data:%s;base64,%s'
                    % (mime, base64.b64encode(data).decode()), k)
    return None


# Font fallback chain: the format names ONE family (`FontFamily="Verdana"`).
# If it is missing on the target machine, the browser takes its DEFAULT FONT -- in
# Chrome that is a serif. Measured on `a format-1.0 sample` (Verdana, not installed on
# the test machine): the texts came out serifed, the
# original is serif-free. Therefore every family gets a chain with
# a matching generic; serif-heavy names must not fall back to sans.
SERIF_NAMEN = ('times', 'georgia', 'garamond', 'cambria', 'serif', 'roman',
               'palatino', 'book antiqua', 'century', 'constantia', 'minion',
               'baskerville', 'cambria', 'bookman', 'perpetua')


def font_stack(name):
    """`Verdana` -> `Verdana,Arial,Helvetica,sans-serif` (Serifen bleiben Serifen)."""
    name = (name or '').strip().strip('"')
    if not name:
        return 'Arial,Helvetica,sans-serif'
    small = name.lower()
    if any(s in small for s in SERIF_NAMEN):
        return f'{name},Times,serif'
    return f'{name},Arial,Helvetica,sans-serif'


def esc(t):
    return html.escape(t, quote=False)


def fmt(x):
    return f'{x:.2f}'.rstrip('0').rstrip('.') or '0'


# ========================================================= Text (WPF -> HTML)
# Cloze context: applies per page and is set BEFORE the objects are drawn
# Only when the page has a word bank WITH a matching gap count
# underscores become gaps; all gaps are the same width so the
# length of a gap gives the word away neither
# does not give the word away. Otherwise the text stays untouched -- underscores
# can simply be typed text as well.
TEXT_GAPS = {'aktiv': False, 'i': 0}


def _esc_gaps(text):
    """Escape text and turn runs of underscores ("_____") into gaps.

    **No solution word and no check:** Easiteach accepts any word in any gap.
    `data-nr` only numbers the gaps (order in the text, for tests)."""
    parts = re.split(r'_{3,}', text)
    out = [esc(parts[0])]
    for t in parts[1:]:
        i = TEXT_GAPS.get('i', 0)
        out.append(f'<span class="luecke" data-nr="{i}"></span>')
        TEXT_GAPS['i'] = i + 1
        out.append(esc(t))
    return ''.join(out)


def flow_to_html(xml, default_size=24.0):
    """WPF vererbt Schrift-Eigenschaften: FlowDocument -> Paragraph -> Run."""
    if not xml:
        return '', ''
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        return f'<p style="margin:0">{esc(xml)}</p>', ''

    inherit = ('FontFamily', 'FontSize', 'Foreground', 'FontWeight', 'FontStyle')
    doc = {k: root.get(k) for k in inherit}

    pad_css = ''
    if root.get('PagePadding'):
        v = [num(x) for x in root.get('PagePadding').split(',')]
        while len(v) < 4:
            v.append(0)
        pad_css = f'padding:{fmt(v[1])}px {fmt(v[2])}px {fmt(v[3])}px {fmt(v[0])}px;'

    return _blocks_html(root, doc, root, default_size), pad_css


# WPF bullet character -> CSS list-style-type. The names are the WPF values
# of `List.MarkerStyle`; "Box" is the little square there (Square for us).
LIST_MARKER = {'Disc': 'disc', 'Circle': 'circle', 'Square': 'square',
               'Box': 'square', 'Decimal': 'decimal',
               'LowerLatin': 'lower-latin', 'UpperLatin': 'upper-latin',
               'LowerRoman': 'lower-roman', 'UpperRoman': 'upper-roman',
               'None': 'none'}


def _blocks_html(node, doc, root, default_size=24.0, leerzeilen=True):
    """Emit the block level of a FlowDocument IN DOCUMENT ORDER.

    `flow_to_html` used to walk `root.iter(Paragraph)`: the order was right but
    the STRUCTURE was lost (lists lost markers and indent)."""
    out = []
    for kind in node:
        if kind.tag == XAML + 'Paragraph':
            out.append(_para_html(kind, doc, root, default_size, leerzeilen))
        elif kind.tag == XAML + 'List':
            out.append(_list_html(kind, doc, root, default_size, leerzeilen))
        elif kind.tag == XAML + 'Table':
            continue                  # Tabellen zeichnet table_to_html
        else:
            # Section/Figure/FlowDocument-Kindelemente: durchlaufen.
            out.append(_blocks_html(kind, doc, root, default_size, leerzeilen))
    return ''.join(h for h in out if h)


def _list_html(lst, doc, root, default_size=24.0, leerzeilen=True):
    """<List> -> <ul>/<ol> with markers (WPF `List.MarkerStyle`).

    * `Decimal`/`LowerRoman`/`UpperLatin` ... are numbered -> <ol>,
      `Disc`/`Circle`/`Square`/`Box` are bullets -> <ul>.
    * The marker sits on the <List> OR on the <ListItem>; the list element wins.
    * `Margin` on the ListItem is the indent."""
    marker = (lst.get('MarkerStyle')
              or next((li.get('MarkerStyle') for li in lst
                       if li.get('MarkerStyle')), 'Disc'))
    style = LIST_MARKER.get(marker, 'disc')
    if style == 'decimal' or 'roman' in style or 'latin' in style:
        start = int(num(lst.get('StartIndex'), 1))
        tag = 'ol'
        start_attr = f' start="{start}"' if start != 1 else ''
    else:
        tag, start_attr = 'ul', ''
    out = [f'<{tag}{start_attr} style="margin:0.1em 0 0.1em 1.5em;padding:0;'
           f'list-style-type:{style}">']
    # Font size of list content: the bullet (::marker) takes
    # the size of the <li> element, NOT that of the text runs. Without matching
    # the digits stood twice as large as the text (measured on `one sample`:
    # Marker 16,5 px, Text 8,25 px).
    _fs = None
    for _p in lst.iter(XAML + 'Paragraph'):
        for _k in _p:
            if _k.get('FontSize'):
                _fs = max(_fs or 0, num(_k.get('FontSize')))
    _fs = _fs or num(doc.get('FontSize'), 24.0)
    _marker_em = _fs * TEXT_FONT_SCALE / TEXT_BASE
    # COLOUR of the bullet: it sits OUTSIDE the text spans and inherits
    # the document colour (`body{color:#eee}` in the dark frame) --
    # on white paper the digits were almost invisible (measured:
    #::marker rgb(238,238,238) with black text). So the colour of the first
    # Laufs mitgeben.
    _col = None
    for _p in lst.iter(XAML + 'Paragraph'):
        for _k in _p:
            if _k.get('Foreground'):
                _col = _k.get('Foreground')
                break
        if _col:
            break
        if _p.get('Foreground'):
            _col = _p.get('Foreground')
            break
    _col = _col or doc.get('Foreground') or '#FF000000'
    for li in lst:
        if li.tag != XAML + 'ListItem':
            continue
        lm = _four(li.get('Margin'))
        stil = f'--li-fs:{_marker_em:.4f}em;--li-color:{text_color(_col)}'
        if lm[0]:
            stil += f';margin-left:{fmt(lm[0])}px'
        out.append(f'<li style="{stil}">'
                   + _blocks_html(li, doc, root, default_size, leerzeilen)
                   + '</li>')
    out.append(f'</{tag}>')
    return ''.join(out)


def _para_html(p, doc, root, default_size=24.0, leerzeilen=True):
    """One <Paragraph> -> HTML. The font inherits from FlowDocument/Paragraph.

    IMPORTANT (three opposite pairs, only two in the HTML):
    a paragraph can carry text NEXT TO the runs -- in `little <Run>large</Run>`
    "little" sits directly in the paragraph, in `<Run>open </Run>close` the
    "close". Before, the paragraph text was only emitted when there was NO run
    at all; otherwise it was dropped. Now the content is split in document
    order: paragraph text, runs, line breaks and the tails between them."""
    inherit = ('FontFamily', 'FontSize', 'Foreground', 'FontWeight', 'FontStyle')
    ctx = dict(doc)
    ctx.update({k: p.get(k) for k in inherit if p.get(k)})
    # xml:space="preserve" means: spaces are content. In the
    # place-value tables of the ZT-1M file there is exactly such a header text without <Run>
    # stored (" HT"); stripping it shifts the column label.
    erhalten = (p.get('{http://www.w3.org/XML/1998/namespace}space') == 'preserve')
    # Font size of the PARAGRAPH: WPF computes the line height from the CONTENT
    # (the largest font in the line), Chrome from the block. If the paragraph carries
    # 24 and the runs 12 (one sample), Chrome made 1.25 x 24 = 30 px out of it
    # line height for 12 px text -- the content needed 892 px in a
    # 555 px box, so `autofit` shrank EVERYTHING to 16.5 px. So: the
    # largest RUN size becomes the paragraph size, the runs then stand
    # relative to it (1em = unchanged). Without a run size the
    # paragraph size.
    _laeufe = [num(k.get('FontSize')) for k in p if k.get('FontSize')]
    p_fs = max(_laeufe) if _laeufe else num(ctx.get('FontSize'), default_size)
    p_em = p_fs * TEXT_FONT_SCALE / TEXT_BASE

    def _span(text, attrs):
        if not text:
            return ''
        a = dict(ctx)
        a.update({k: attrs.get(k) for k in inherit if attrs.get(k)})
        sty = []
        if a.get('FontSize'):
            # Font size relative to the PARAGRAPH (not the container) -- the
            # paragraph itself carries its size as em (p_em), otherwise
            # the size would be applied twice.
            sty.append(f'font-size:{num(a["FontSize"], p_fs) / p_fs:.4f}em')
        fw = (a.get('FontWeight') or '').lower()
        if (fw.isdigit() and int(fw) >= 600) or fw == 'bold':
            sty.append('font-weight:bold')
        fi = (a.get('FontStyle') or '').lower()
        if fi in ('italic', 'oblique'):
            sty.append('font-style:italic')
        if a.get('Foreground'):
            sty.append('color:' + text_color(a['Foreground']))
        if a.get('FontFamily') and a['FontFamily'] != 'Arial':
            sty.append(f'font-family:{font_stack(a["FontFamily"])}')
        # Highlighter: `<Run Background="#FFD9D9D9">` tints the text run
        # (one sample page 2). Not inheritable -- only the run itself carries it.
        _bg = attrs.get('Background')
        if _bg:
            _bgc = wpf_color(_bg)
            if _bgc != 'none':
                sty.append('background-color:' + _bgc)
        # superscript/subscript: `BaselineAlignment="Superscript|Subscript"`.
        # DELIBERATELY WITHOUT extra shrinking: the format carries the
        # font size itself (12 px for the footnote "1", 6 px for the
        # small index "Mensch"). A second shrink -- browser <sup> takes
        # 0.83em -- turned 6 px into 5 px and 12 px into 10 px. Here
        # only the BASELINE is shifted, the size stays as stored.
        #
        # The offset is MEASURED on the original rendering (screenshot
        # `the reference screenshot`, evaluated with
        # connected components): the superscript digits "2,3" are 22 px
        # high -- exactly like the capitals of the body text (N = 22 px),
        # so NOT shrunk -- and their baseline sits 17 px higher.
        # At 12 px font that is 17 / 2.5205 = 6.7 px = 0.56 em.
        # the browser's `vertical-align:super` shifts only ~0.33 em.
        _ba = attrs.get('BaselineAlignment') or ''
        if _ba == 'Superscript':
            sty.append('vertical-align:0.56em')
        elif _ba == 'Subscript':
            sty.append('vertical-align:-0.21em')
        # Underline is either an attribute OR a child node
        # `<Run.TextDecorations><TextDecoration Location="Underline"/></…>`
        # (the link text in a sample file).
        if ('Underline' in (attrs.get('TextDecorations') or '')
                or (hasattr(attrs, 'find')
                    and attrs.find('.//' + XAML + 'TextDecoration') is not None)):
            sty.append('text-decoration:underline')
        t = _esc_gaps(text) if (TEXT_GAPS.get('aktiv') and '___' in text) \
            else esc(text)
        return f'<span style="{chr(59).join(sty)}">{t}</span>' if sty else t

    parts = [_span(p.text or '', {})]
    for kind in p:
        if kind.tag == XAML + 'Run':
            # The run text is not always in run.text: in
            # `<Run><Run.TextDecorations>…</…>www.cbiproject.net</Run>` liegt er
            # in the tail of the child -- hence the whole run text.
            parts.append(_span(''.join(kind.itertext()), kind))
        elif kind.tag == XAML + 'LineBreak':
            parts.append('<br>')
        parts.append(_span(kind.tail or '', {}))
    inhalt = ''.join(parts)
    if not erhalten:
        inhalt = inhalt.strip()
    al = (p.get('TextAlignment') or root.get('TextAlignment') or 'Left').lower()
    if not inhalt:
        # EMPTY paragraph = blank line. Without height the spacings vanish
        # (the link sits in the middle of the text block in the original,
        # with us directly below the body text). In TABLE CELLS this does
        # NOT apply: there the cell sets the height -- with blank lines the
        # tables got too tall (measured: zt1m 216.3 instead of 202.2; jesu 562.8 instead of
        # 528.7), because the original does not count empty paragraphs in cells.
        if not leerzeilen:
            return ''
        return (f'<p style="margin:0;height:1.25em;font-size:{p_em:.4f}em;'
                f'text-align:{al}"></p>')
    return (f'<p style="margin:0;font-size:{p_em:.4f}em;text-align:{al}">'
            f'{inhalt}</p>')


# ================================================================ resources
MAGIC = [(b'\x89PNG', 'png'), (b'\xff\xd8\xff', 'jpg'), (b'GIF8', 'gif'),
         (b'BM', 'bmp'), (b'II*\x00', 'tif'), (b'MM\x00*', 'tif'),
         (b'RIFF', 'webp'), (b'%PDF', 'pdf'),
         # Audio (sample files): ID3 header or plain MPEG frame
         (b'ID3', 'mp3'), (b'\xff\xfb', 'mp3'), (b'OggS', 'ogg')]


def snifftype(data):
    for sig, ext in MAGIC:
        if data.startswith(sig):
            return ext
    return None


_WARNED = set()


def warn_missing(module, what):
    """Optional third-party module missing: say so once instead of silently
    leaving the image untouched (and never label the bytes with a wrong type)."""
    if module not in _WARNED:
        _WARNED.add(module)
        print(f'WARNING: {module} is missing -- {what} left untouched',
              file=sys.stderr)


def to_web_image(data, ext):
    """BMP/TIFF/P -> PNG. GIF stays GIF: the browser animates GIFs in <image>,
    a conversion would destroy the animation (v0.34)."""
    if ext in ('png', 'jpg', 'webp', 'gif'):
        return data, ext
    try:
        from PIL import Image
    except ImportError:
        warn_missing('Pillow', 'image conversion (BMP/TIFF)')
        return data, ext
    im = Image.open(io.BytesIO(data))
    alpha = im.mode in ('RGBA', 'LA') or 'transparency' in im.info
    im = im.convert('RGBA' if alpha else 'RGB')
    buf = io.BytesIO()
    im.save(buf, 'PNG', optimize=True)
    return buf.getvalue(), 'png'


def color_rgb(s):
    """'#FFAARRGGBB' -> (r, g, b)."""
    h = (s or '').strip().lstrip('#') or '000000'
    if len(h) == 8:
        h = h[2:]
    if len(h) != 6:
        return (255, 255, 255)
    return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))


def colour_key(data, color, tol, weich=False):
    """<ColourKeyEffect Color="#AARRGGBB" Tolerance="0..1"/> = Easiteach
    fades out one colour ("colour transparent", like a chroma key). First
    real values in a sample page: 13 images with a white background that
    appear as cut-out shapes on the page.

    Distance = **largest channel distance** (Chebyshev), tolerance as a share
    0..1 of the 255 levels. Evidence: the tolerances lie at 0.03..0.20, i.e.
    8..50 levels -- exactly the order of magnitude of JPEG noise on white
    ground (3..8 levels) and of light grey edges.

    `weich` = alpha ramp instead of a hard edge (against JPEG fringes). Which
    variant Easiteach uses was decided by comparing with its own page preview
    (test_geometrie)."""
    try:
        from PIL import Image
        import numpy as np
    except ImportError:
        warn_missing('numpy', 'ColourKey (image not cut out)')
        return data, (snifftype(data) or 'jpg')
    im = Image.open(io.BytesIO(data)).convert('RGBA')
    a = np.array(im)
    kr, kg, kb = color
    rgb = a[..., :3].astype(np.int16)
    d = np.maximum(np.maximum(np.abs(rgb[..., 0] - kr),
                              np.abs(rgb[..., 1] - kg)),
                   np.abs(rgb[..., 2] - kb)).astype(np.float32)
    schwelle = max(tol * 255.0, 1e-6)
    if weich:
        neu = np.clip(d / schwelle, 0, 1) * 255.0
        a[..., 3] = np.minimum(a[..., 3], neu.astype(np.uint8))
    else:
        a[..., 3] = np.where(d <= schwelle, 0, a[..., 3]).astype(np.uint8)
    buf = io.BytesIO()
    Image.fromarray(a, 'RGBA').save(buf, 'PNG', optimize=True)
    return buf.getvalue(), 'png'


PIXEL_EFFEKTE = {'MonochromeEffect', 'OldMovieEffect', 'PixelateEffect',
                 'SwirlEffect', 'RippleEffect', 'WaveWarpEffect',
                 'ZoomBlurEffect', 'DirectionalBlurEffect', 'DropShadowEffect'}


def _pil(data):
    from PIL import Image
    return Image.open(io.BytesIO(data)).convert('RGBA')


def _png(im):
    buf = io.BytesIO()
    im.save(buf, 'PNG', optimize=True)
    return buf.getvalue()


def _bilinear(a, xs, ys, wrap=False):
    """Colour at fractional source coordinates.

    `wrap` = sample around instead of transparent outside. MEASURED:
    Easiteach tiles when WARPING (swirl, wave warp, ripple) -- hence the
    frayed, speckled edge in the original rendering. Without wrap the edges
    stay smooth and the images look too well-behaved."""
    import numpy as np
    h, w = a.shape[:2]
    if wrap:
        xs = np.mod(xs, w)
        ys = np.mod(ys, h)
    x0 = np.floor(xs)
    y0 = np.floor(ys)
    fx = (xs - x0)[..., None]
    fy = (ys - y0)[..., None]
    xi = x0.astype(int)
    yi = y0.astype(int)
    ok = (xi >= 0) & (xi < w - 1) & (yi >= 0) & (yi < h - 1)
    xi = np.clip(xi, 0, w - 2)
    yi = np.clip(yi, 0, h - 2)
    out = (a[yi, xi] * (1 - fx) * (1 - fy) + a[yi, xi + 1] * fx * (1 - fy)
           + a[yi + 1, xi] * (1 - fx) * fy + a[yi + 1, xi + 1] * fx * fy)
    out[~ok] = 0
    return out


def pixel_effect(data, tag, at):
    """Compute one pixel effect onto the image data -> (PNG bytes, 'png').

    All dimensions are measured on the original rendering (screenshot
    `the reference screenshot`, 2,382 screenshot px per logical px), not
    guessed -- where only an estimate was possible, it says so."""
    try:
        import numpy as np
        from PIL import Image, ImageFilter
    except ImportError:
        warn_missing('numpy', f'{tag} (pixel effect not applied)')
        return data, (snifftype(data) or 'png')
    im = _pil(data)
    w, h = im.size
    a = np.array(im).astype(np.float32)

    def _outward(arr):
        return _png(Image.fromarray(np.clip(arr, 0, 255).astype(np.uint8),
                                    'RGBA')), 'png'

    if tag == 'MonochromeEffect':
        g = a[..., 0] * 0.299 + a[..., 1] * 0.587 + a[..., 2] * 0.114
        a[..., 0] = a[..., 1] = a[..., 2] = g
        return _outward(a)

    if tag == 'OldMovieEffect':
        # MEASURED: coat red (196,35,39) -> (114,102,83) and the white beard
        # -> (196,177,141). Sepia alone turns white into white again; the
        # original is ADDITIONALLY darkened. Sepia + factor 0.78 matches
        # both measuring points.
        m = np.array([[0.393, 0.769, 0.189],
                      [0.349, 0.686, 0.168],
                      [0.272, 0.534, 0.131]], np.float32)
        a[..., :3] = np.clip(a[..., :3] @ m.T, 0, 255) * 0.78
        return _outward(a)

    if tag == 'PixelateEffect':
        # MEASURED: block edge ~2.8 logical px at 117.5 px width = 50 blocks
        # -> `PixelCounts` is the number of blocks across the width.
        n = max(2, int(num(at.get('PixelCounts'), 50)))
        small = im.resize((n, max(2, round(h * n / w))), Image.NEAREST)
        return _png(small.resize((w, h), Image.NEAREST)), 'png'

    if tag == 'DropShadowEffect':
        # MEASURED: the shadow sits ~7 logical px LOWER than the figure.
        # `Distance` is therefore in logical px -- in the source image (2000 px for
        # 117.5 logical = factor 17) that is ~85 px. 5
        # SOURCE pixels were wrong, the shadow was invisible. The angle counts
        # the other way round: 270 degrees gives "down" (+y).
        d_log = num(at.get('Distance'), 5)
        d = d_log * max(w, h) / 118.0
        ang = math.radians(num(at.get('Angle'), 270))
        color = color_rgb(at.get('Color') or '#FF000000')
        sch = Image.new('RGBA', (w, h), color + (0,))
        sch.putalpha(im.split()[3].point(lambda v: int(v * 0.90)))
        sch = sch.filter(ImageFilter.GaussianBlur(max(1.0, d * 0.30)))
        reason = Image.new('RGBA', (w, h), (0, 0, 0, 0))
        reason.paste(sch, (int(round(-d * math.cos(ang))),
                          int(round(d * math.sin(ang)))), sch)
        return _png(Image.alpha_composite(reason, im)), 'png'

    # ---- distortions: common inverse mapping ---------------------------
    xs, ys = np.meshgrid(np.arange(w, dtype=np.float32),
                         np.arange(h, dtype=np.float32))
    cx, cy = w / 2.0, h / 2.0
    dx_, dy_ = xs - cx, ys - cy
    r = np.hypot(dx_, dy_)
    R = 0.5 * math.hypot(w, h)          # Bezugsradius (Mitte -> Ecke)

    if tag == 'SwirlEffect':
        # `Strength` = twist in the centre in radians (10 rad = 1.6 turns)
        # MEASURED on the strength sheet: at Strength 3 there is hardly any twist
        # to see, at 10 about one turn -> factor 0.5.
        t = num(at.get('Strength'), 0) * 0.5 * np.clip(1.0 - r / R, 0.0, 1.0)
        c, s = np.cos(t), np.sin(t)
        return _outward(_bilinear(a, cx + dx_ * c - dy_ * s,
                               cy + dx_ * s + dy_ * c, wrap=True))

    if tag == 'WaveWarpEffect':
        # `WaveSize` = wavelength in SOURCE pixels (reference: 2000 px image)
        # MEASURED on the strength sheet: `WaveSize` changes ONLY the wavelength --
        # the extent stays practically the same at 80/162.5/320 (0.666 /
        # 0.675 / 0.672). So the amplitude is a FIXED value and not
        # coupled to the wavelength (lam/3 is wrong).
        lam = max(2.0, num(at.get('WaveSize'), 100.0) * max(w, h) / 2000.0)
        amp = 0.03 * max(w, h)
        return _outward(_bilinear(a, xs + amp * np.sin(2 * math.pi * ys / lam), ys,
                               wrap=True))

    if tag == 'RippleEffect':
        # Rings around the centre: `Amplitude` = strength, `Frequency` = ring count
        # MEASURED: amplitude 0.2 already shows clear rings -> factor 0.6
        # (0.12: at 0.2 almost nothing was visible).
        amp = num(at.get('Amplitude'), 0.5) * R * 0.45
        # MEASURED: ~20-32 rings across the image -> `Frequency` halved
        ringe = max(1.0, num(at.get('Frequency'), 50) / 5.0)
        versatz = amp * np.sin(2 * math.pi * ringe * r / R)
        f = np.where(r > 1e-3, versatz / np.maximum(r, 1e-3), 0.0)
        return _outward(_bilinear(a, xs - dx_ * f, ys - dy_ * f, wrap=True))

    if tag == 'ZoomBlurEffect':
        amt = num(at.get('Amount'), 0.2)
        n = 8
        acc = np.zeros_like(a)
        for i in range(n):                      # rays outwards
            fk = 1.0 + amt * i / (n - 1)
            acc += _bilinear(a, cx + dx_ / fk, cy + dy_ / fk)
        return _outward(acc / n)

    if tag == 'DirectionalBlurEffect':
        amt = num(at.get('Amount'), 0.05)
        angle = math.radians(num(at.get('Angle'), 0))
        # MEASURED: the content stays only slightly wider than the figure
        # (x 186 px versus y 214 px in the 280 px field) -> SHORT tail,
        # length = amount x image width.
        L = amt * max(w, h) * 3.0
        n = 10
        acc = np.zeros_like(a)
        for i in range(n):
            o = (i - (n - 1) / 2.0) * (L / (n - 1))
            acc += _bilinear(a, xs - o * math.cos(angle),
                             ys - o * math.sin(angle))
        return _outward(acc / n)

    return _png(im), 'png'


def nib_color(assets, src):
    """Read the writing colour from the tool icon.

    The .etng carries NO pen colour -- that is an Easiteach setting.
    The tool icon shows it though: the nib is the most colourful tone of the
    icon (saturation >= 0.5 and brightness >= 0.4; the dark icon frame sits at
    S 0.29 / V 0.23 and drops out). If the icon is colourless (grey/black,
    e.g. <Tool Type="BlackPen">), the darkest tone with a notable area
    applies -- i.e. black.

    Measured on a sample page (both icons 61x61 PNG):
      BlackPen  0 coloured pixels of 3594 -> #000000
      BluePen   446 coloured pixels, most frequent tone (75,97,255) -> #4b61ff
    Without icon or without PIL: None (then the default stroke stays)."""
    try:
        from PIL import Image
        import colorsys
        name = assets.resolve(src) if src else None
        if not name:
            return None
        with Image.open(io.BytesIO(assets.zf.read(name))) as im:
            colors = im.convert('RGBA').getcolors(maxcolors=1 << 20) or []
    except Exception:
        return None
    opak = [(n, c) for n, c in colors if c[3] > 200]
    if not opak:
        return None
    gesamt = sum(n for n, _ in opak)
    bunt = []
    for n, c in opak:
        s = colorsys.rgb_to_hsv(c[0] / 255, c[1] / 255, c[2] / 255)
        if s[1] >= 0.5 and s[2] >= 0.4:
            bunt.append((n, c))
    if sum(n for n, _ in bunt) >= max(20, 0.01 * gesamt):
        _, c = max(bunt, key=lambda t: t[0])          # haeufigster Minenton
        return '#%02x%02x%02x' % c[:3]
    dunkel = [(n, c) for n, c in opak if n >= 10] or opak
    _, c = min(dunkel, key=lambda t: (max(t[1][:3]), -t[0]))
    return '#%02x%02x%02x' % c[:3]


def image_size(data):
    """Pixel dimensions of an image file -- for the viewBox of the <symbol>.
    Without Pillow (or with an unknown format) there are no references, then
    the image is embedded directly as before."""
    try:
        from PIL import Image
        with Image.open(io.BytesIO(data)) as im:
            return im.size
    except Exception:
        return None


class Assets:
    """Fetch images from resources/. The file extension is unreliable:
    .kqb and .xyh are actually JPEGs -- hence magic bytes."""

    def __init__(self, zf, inline=True):
        self.zf = zf
        self.inline = inline
        self.cache = {}
        self.out = {}
        self.names = [n for n in zf.namelist() if n.startswith('resources/')]
        # Images are embedded ONCE and reused via <symbol>/<use>
        # Without that every <image> carries its full data URL: in
        # one file has 111 occurrences of the same JPEG ->
        # 181 MB instead of ~5 MB HTML.
        self.size = {}       # src -> (width, height) of the image file
        self.ids = {}        # src -> symbol-id (dokumentweit stabil)
        self.used = []       # src in order of first use (per page)

    def resolve(self, src):
        if not src:
            return None
        p = src.replace('\\', '/').strip()
        cand = 'resources/' + p
        if cand in self.zf.namelist():
            return cand
        base = p.split('/')[-1].lower()
        for n in self.names:
            if n.lower().endswith('/' + base):
                return n
        return None

    def url(self, src):
        if src in self.cache:
            return self.cache[src]
        name = self.resolve(src)
        if not name:
            self.cache[src] = ''
            return ''
        data = self.zf.read(name)
        ext = snifftype(data) or name.rsplit('.', 1)[-1].lower()
        data, ext = to_web_image(data, ext)
        self.size[src] = image_size(data)
        if self.inline:
            mime = {'png': 'image/png', 'jpg': 'image/jpeg', 'webp': 'image/webp',
                    'gif': 'image/gif'}.get(ext, 'image/png')
            u = f'data:{mime};base64,' + base64.b64encode(data).decode()
        else:
            fname = f'{len(self.out):03d}.{ext}'
            u = 'assets/' + fname
            self.out[fname] = data
        self.cache[src] = u
        return u

    # Audio does NOT go through to_web_image (that would point PIL at an MP3
    # file); own MIME table by the same magic-byte principle.
    AUDIO_MIME = {'mp3': 'audio/mpeg', 'wav': 'audio/wav', 'ogg': 'audio/ogg',
                  'm4a': 'audio/mp4', 'aac': 'audio/aac', 'flac': 'audio/flac'}

    def audio_url(self, src):
        """Audio file from resources/ as data URL (inline) or assets/ file.

            Everything stays in ONE file: the MP3 is base64-embedded, not linked."""
        if src in self.cache:
            return self.cache[src]
        name = self.resolve(src)
        if not name:
            self.cache[src] = ''
            return ''
        data = self.zf.read(name)
        ext = snifftype(data) or name.rsplit('.', 1)[-1].lower()
        mime = self.AUDIO_MIME.get(ext, 'application/octet-stream')
        if self.inline:
            u = f'data:{mime};base64,' + base64.b64encode(data).decode()
        else:
            fname = f'{len(self.out):03d}.{ext}'
            u = 'assets/' + fname
            self.out[fname] = data
        self.cache[src] = u
        return u

    def key_url(self, src, color, tol, weich=False):
        """Image with ColourKeyEffect as data URL. Every colour/tolerance combination
            is its own result -- hence its own cache (the same source can occur
            with different tolerances)."""
        key = ('ck', src, color, round(tol, 6), bool(weich))
        if key in self.cache:
            return self.cache[key]
        name = self.resolve(src)
        if not name:
            self.cache[key] = ''
            return ''
        data = self.zf.read(name)
        ext = snifftype(data) or name.rsplit('.', 1)[-1].lower()
        data, ext = to_web_image(data, ext)      # BMP/TIFF -> PNG
        data, ext = colour_key(data, color, tol, weich)
        mime = 'image/png' if ext == 'png' else 'image/jpeg'
        if self.inline:
            u = f'data:{mime};base64,' + base64.b64encode(data).decode()
        else:
            fname = f'{len(self.out):03d}.{ext}'
            u = 'assets/' + fname
            self.out[fname] = data
        self.cache[key] = u
        return u

    def effekt_url(self, src, tag, at):
        """Image with a PIXEL effect as data URL.

            Every combination of source, effect and parameters is its own result --
            own cache as with ColourKey."""
        key = ('px', src, tag, tuple(sorted(at.items())))
        if key in self.cache:
            return self.cache[key]
        name = self.resolve(src)
        if not name:
            self.cache[key] = ''
            return ''
        data = self.zf.read(name)
        ext = snifftype(data) or name.rsplit('.', 1)[-1].lower()
        data, ext = to_web_image(data, ext)
        data, ext = pixel_effect(data, tag, at)
        mime = 'image/png' if ext == 'png' else 'image/jpeg'
        if self.inline:
            u = f'data:{mime};base64,' + base64.b64encode(data).decode()
        else:
            fname = f'{len(self.out):03d}.{ext}'
            u = 'assets/' + fname
            self.out[fname] = data
        self.cache[key] = u
        return u

    def raw(self, src):
        """Raw bytes of a resource (e.g. the PDF of a <Document>).

            Not an image path: nothing is converted here, the file stays as it lies
            in the .etng archive."""
        name = self.resolve(src)
        return self.zf.read(name) if name else b''

    def ref(self, src):
        """Symbol id for a <use>, or None (then embed directly)."""
        u = self.url(src)
        if not u or not self.size.get(src):
            return None
        if src not in self.ids:
            self.ids[src] = f'i{len(self.ids) + 1}'
        if src not in self.used:
            self.used.append(src)
        return self.ids[src]

    def defs_markup(self):
        """<defs> with one <symbol> per image used on this page.

            Why symbol+viewBox: <use> with width/height only scales an element with
            its own coordinate system. preserveAspectRatio="none" keeps the
            behaviour of the direct <image> embedding (Easiteach pulls the image
            into the object box regardless of the aspect ratio)."""
        if not self.used:
            return ''
        out = ['<defs>']
        for src in self.used:
            w, h = self.size[src]
            out.append(f'<symbol id="{self.ids[src]}" viewBox="0 0 {fmt(w)} {fmt(h)}" '
                       f'preserveAspectRatio="none">'
                       f'<image x="0" y="0" width="{fmt(w)}" height="{fmt(h)}" '
                       f'href="{self.url(src)}"/></symbol>')
        out.append('</defs>')
        return ''.join(out)


# ============================================================== Formen-Daten
# Shapes without geometry in the XML. Path in a 100x100 coordinate system.
def _star(spitzen, inner=0.42):
    """Star/ray shape as a path in the 100 box.
    `spitzen` points, inner radius as a share of the outer radius.
    Needed for `<Asterisk>` and `<Explosion>` -- both carry NO geometry in the
    XML, the shape exists only in the Easiteach library."""
    pts = []
    for i in range(spitzen * 2):
        r = 50.0 if i % 2 == 0 else 50.0 * inner
        a = math.pi * i / spitzen
        pts.append((50 + r * math.sin(a), 50 - r * math.cos(a)))
    return 'M' + ' L'.join(f'{x:.2f} {y:.2f}' for x, y in pts) + ' Z'


GLYPHS = {
    'Heart': 'M50 88 C20 66 4 50 4 32 C4 16 16 6 30 6 C40 6 47 12 50 18 '
             'C53 12 60 6 70 6 C84 6 96 16 96 32 C96 50 80 66 50 88 Z',
    'LightningBolt': 'M58 0 L18 52 H42 L34 100 L82 42 H56 Z',
    'CloudCallout': 'M20 70 C4 70 2 50 16 44 C10 24 34 12 48 24 '
                    'C60 4 92 10 90 34 C104 40 100 68 84 70 Z',
    # ---- five library shapes without geometry in the XML -------------
    # Reference: high-resolution screenshot.
    # the reference screenshot). Dimensions set, not measured pixel-exact.
    'SemiCircle': 'M0 100 A50 100 0 0 1 100 100 Z',
    'Asterisk': _star(6, 0.50),
    'Explosion': _star(12, 0.46),
    'Wave': ('M0 22 C20 8 40 8 50 20 C60 32 80 32 100 18 '
             'L100 78 C80 92 60 92 50 80 C40 68 20 68 0 82 Z'),
    'Cloud': ('M22 84 C6 84 0 66 12 56 C4 38 20 24 34 32 C40 12 64 8 74 24 '
              'C92 18 102 36 94 50 C104 62 94 84 78 84 Z'),
}

# Label font sizes are in POINTS, the geometry in pixels -- hence
# 96/72 = 4/3. Evidence: calibration against the original preview
# gives 1.32 as the optimum; 16 pt = 21.3 px fills
# the little box (46.9 px) exactly as it looks in Easiteach. At 16 px
# the text would be too narrow, and an off-centre position would show.
LABEL_FONT_SCALE = float(os.environ.get('ETNG_LABEL_SCALE', '1.15'))
# Share of the box width that the text takes (from the original preview:
# text width 43.4 px at box width 46.9 px).
LABEL_TEXT_WIDTH = float(os.environ.get('ETNG_LABEL_WIDTH', '0.93'))

# Font sizes in FlowDocument texts (Text, SpeechBubble...). Whether they also apply in
# points, is calibrated separately -- default 1.0 = unchanged.
TEXT_FONT_SCALE = float(os.environ.get('ETNG_TEXT_SCALE', '1.0'))
# Reference size of the text spans: this is the size of the container (foreignObject div
# or table root) -- spans use `em` relative to it so `autofit`
# can scale the whole text with ONE setting on the container.
TEXT_BASE = 24.0

# Line height in table cells. The header row of an Easiteach table is exactly
# one text line high; measured on the original previews (24 px font, 1 px
# padding top/bottom): 24 * 1.2 + 2 = 30.8 px, in the preview 31...33 px.
TABLE_LINE = float(os.environ.get('ETNG_TABLE_LINE', '1.2'))

# Speech bubble geometry -- measured from the Easiteach preview images
# (orange and blue bubble agree within 1 %). Tail = long thin
# tongue up to 103 % of the height, i.e. up to the figure's mouth.
BUBBLE = dict(inset_x=0.055, inset_y=0.032, body_h=0.52,
              tail_from=0.31, tail_to=0.48, tip_x=0.10, tip_y=1.03,
              radius=0.13)


# ================================================================= Renderer
class Obj:
    """Everything a drawing function needs to know about an object."""

    def __init__(self, el, assets, report, by_id=None, page_els=None, profile=None):
        self.el = el
        self.tag = el.tag
        self.assets = assets
        self.report = report
        self.page_els = page_els or []
        self.profile = profile
        # Resolve references (<Children>GUID</Children>) to concrete objects --
        # NumberGrid needs the position of its numbers to compute its tile size
        # bestimmen.
        self.by_id = by_id or {}
        self.child_els = []
        if by_id:
            for c in el.findall('Children'):
                ref = (c.text or '').strip()
                if ref in by_id:
                    self.child_els.append(by_id[ref])
        self.x = num(el.get('Left'))
        self.y = num(el.get('Top'))
        self.w = num(el.get('Width'))
        self.h = num(el.get('Height'))
        self.rot = num(el.get('RotateAngle'))
        self.opacity = num(el.get('Opacity'), 1.0)
        # Format 1.0 (`a format-1.0 sample`, 2010) names the attribute `LockState`
        # (plus `IsLocked="false|true"`). Without this alias ALL objects
        # of such files would be locked -- in `a format-1.0 sample` the two circles
        # and the cover pill are `LockState="None"`, all practice would be dead.
        # Newer formats (1.5+) write `LockStateValue`; that takes precedence.
        self.lock = (el.get('LockStateValue') or el.get('LockState')
                     or 'Lock')
        self.fill = wpf_color(el.get('Fill')) if el.get('Fill') else 'none'
        st = el.find('Stroke')
        self.s_color = wpf_color(st.get('Color')) if st is not None else 'none'
        self.s_width = num(st.get('Width')) if st is not None else 0
        # --- Special adjustment from a profile (per file), e.g. arbitrary
        # colour changes on click instead of just "invert". The colours become
        # currentColor in the SVG; the JavaScript then only sets `color`.
        p = (profile or {}).get('objects', {}).get(el.get('Id'))
        self.colors, self.color_start = None, 0
        if p and p.get('colors'):
            self.colors = list(p['colors'])
            start = p.get('start', 0)
            self.color_start = (self.colors.index(start) if start in self.colors
                               else int(start)) if isinstance(start, (str, int)) else 0
            self.color_start %= len(self.colors)
            if self.fill != 'none':
                self.fill = 'currentColor'
            if self.s_width > 0 and self.s_color != 'none':
                self.s_color = 'currentColor'
        self.dash = ''
        if st is not None and st.get('StrokeDashArray'):
            da = [num(v) for v in st.get('StrokeDashArray').split(',')]
            if len(da) > 1 and da[1] > 0:
                self.dash = f' stroke-dasharray="{fmt(da[0] * self.s_width)},{fmt(da[1] * self.s_width)}"'
        # Extra data attributes that a renderer sets itself (audio widget)
        self.zusatz = ''
        self.text_box = (0.0, 0.0, self.w, self.h)
        self.text_html, self.pad_css = '', ''
        # Tables bring their own geometry and fill the object box
        # (no autofit -- otherwise the browser shrinks the font crookedly).
        self.full_box = False
        tc = el.find('ElementText/TextContent')
        if tc is not None:
            self.text_html, self.pad_css = flow_to_html(tc.text)
        content = el.find('Content')
        if content is not None:
            self.text_html, self.pad_css = flow_to_html(content.text)

    @property
    def stroke(self):
        if self.s_width <= 0:
            return 'stroke="none"'
        return f'stroke="{self.s_color}" stroke-width="{fmt(self.s_width)}"{self.dash}'

    def path_d(self):
        pts = points(self.el.get('Points') or self.el.get('PointsAsString'))
        return ' '.join(f'{fmt(px)},{fmt(py)}' for px, py in pts), pts


def notes_text(xml):
    """Page notes (not part of the presentation) as plain text."""
    if not xml:
        return ''
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        return ' '.join(xml.split())
    rows = [' '.join(''.join(p.itertext()).split())
              for p in root.iter(XAML + 'Paragraph')]
    return '\n'.join(z for z in rows if z)


def _background_image(o):
    """BackgroundImage: page background (frame template/theme of the file).
    Format 1.0 (`a format-1.0 sample`) carries the source as attribute
    `Path="<guid>\\background_general.png"` (plus `Style="Fill"`), newer
    versions as child `<Source>`. Both are read -- the path has the same form
    as a `<Source>` (`guid\\file`), so `Assets.url` resolves it.
    **The geometry is completely missing in 1.0** (no Left/Top/Width/Height):
    it is always the whole page (`report['_page_wh']`), otherwise it would be
    0x0 and invisible. It is drawn UNDER all objects (the caller takes care:
    in 1.0 it is the LAST child of the page)."""
    src = o.el.findtext('Source') or o.el.get('Path') or ''
    if not src:
        return []
    u = o.assets.url(src)
    if not u:
        o.report['missing_images'].append(src)
        return []
    bw, bh = o.report.get('_page_wh', (o.w, o.h))
    # MEASURED on `one sample` page 2: `Style="Fill"` means FIT here (the
    # whole image is visible, aspect ratio kept) -- with "slice" (cover)
    # only the torso was visible. `a format-1.0 sample` (format 1.0) stays
    # congruent because its frame template has the same aspect ratio.
    return [f'<image x="0" y="0" width="{bw:g}" height="{bh:g}" '
            f'preserveAspectRatio="xMidYMid meet" href="{u}"/>']


def _image(o):
    src = o.el.findtext('Source') or ''
    # PIXEL effects: warps/sepia/pixelate cannot be expressed as
    # SVG filters -- they are computed onto the pixels. Precedence over
    # ColourKey, because `one sample` carries only ONE effect per image.
    for kind in o.el:
        if kind.tag in PIXEL_EFFEKTE:
            u = o.assets.effekt_url(src, kind.tag, dict(kind.attrib))
            if not u:
                o.report['missing_images'].append(src)
                return []
            o.report['pixel_effect'] = o.report.get('pixel_effect', 0) + 1
            o.report.setdefault('pixel_effects', {})
            o.report['pixel_effects'][kind.tag] = (
                o.report['pixel_effects'].get(kind.tag, 0) + 1)
            # If this object is the target of an <EnableDisableEffect>, the
            # UNFILTERED image is embedded too: the click then swaps the
            # image (a computed effect cannot be switched off).
            _aus = ''
            if o.el.get('Id') in (o.report.get('_effect_targets') or ()):
                _u0 = o.assets.url(src)
                if _u0:
                    _aus = f' data-pxaus="{_u0}"'
                    o.report['pixel_effect_switchable'] = (
                        o.report.get('pixel_effect_switchable', 0) + 1)
            return [f'<image data-pixeleffekt="{kind.tag}"{_aus} x="0" y="0" '
                    f'width="{fmt(o.w)}" height="{fmt(o.h)}" '
                    f'preserveAspectRatio="none" href="{u}"/>']
    # ColourKeyEffect: the key colour becomes transparent. Then NO <symbol>
    # (each key variant is its own image), but embedded directly.
    ck = o.el.find('ColourKeyEffect')
    if ck is not None:
        color = color_rgb(ck.get('Color'))
        tol = num(ck.get('Tolerance'), 0.0)
        u = o.assets.key_url(src, color, tol, WEICH)
        if not u:
            o.report['missing_images'].append(src)
            return []
        o.report['colourkey'] = o.report.get('colourkey', 0) + 1
        # data-colourkey marks the image for the test (alpha at the edge = 0).
        return [f'<image data-colourkey="1" x="0" y="0" width="{fmt(o.w)}" '
                f'height="{fmt(o.h)}" preserveAspectRatio="none" href="{u}"/>']
    sid = o.assets.ref(src)
    if sid:
        o.report['image_refs'] = o.report.get('image_refs', 0) + 1
        return [f'<use href="#{sid}" width="{fmt(o.w)}" height="{fmt(o.h)}"/>']
    u = o.assets.url(src)
    if not u:
        o.report['missing_images'].append(src)
        return []
    return [f'<image x="0" y="0" width="{fmt(o.w)}" height="{fmt(o.h)}" '
            f'preserveAspectRatio="none" href="{u}"/>']


# Document object: <Document Title="<title>.pdf"><Source>resources/<guid>/
# <file>.pdf</Source></Document>. The format carries NO drawing -- the
# GUI shows a file icon in the object box (in the preview of a sample
# file page 9 a ~30 px PDF icon top left in the 100x100 box).
# The file itself sits in the archive and is embedded as base64 (the file
# stays ONE file); the click opens it via a blob URL -- a
# data: reference would be blocked by Chrome as a top-level navigation.
DOK_COLOR = {'pdf': '#c0392b', 'doc': '#2b579a', 'docx': '#2b579a',
             'odt': '#1a7ab2', 'odp': '#b7472a', 'ods': '#217346',
             'txt': '#4d4d4d', 'rtf': '#4d4d4d', 'ppt': '#c0504d',
             'pptx': '#c0504d', 'xls': '#217346', 'xlsx': '#217346'}


def _document(o):
    src = o.el.findtext('Source') or ''
    name = os.path.basename((src or '').replace('\\', '/')) or 'document'
    title = o.el.get('Title') or name
    raw = o.assets.raw(src)
    if not raw:
        o.report['missing_documents'] = o.report.get('missing_documents', 0) + 1
        return []
    endung = (name.rsplit('.', 1)[-1] if '.' in name else '').lower()
    mime = 'application/pdf' if raw[:4] == b'%PDF' else 'application/octet-stream'
    dok = o.report.setdefault('_documents', {})
    did = f'dok{len(dok) + 1}'
    dok[did] = (mime, name, base64.b64encode(raw).decode())
    o.report['document'] = o.report.get('document', 0) + 1
    o.zusatz = f' data-doc="{did}"'
    # Icon: sheet with a dog-ear + ribbon with the extension. Size and position
    # are measured on the original preview: the icon is ~30 px wide there
    # and ~58 px high and sits at the LEFT edge of the object box (page 9 of the
    # a sample file: box 68.1/216.7, 100x100, symbol about 80..107 / 210..270).
    # It used to be a 66 px card WITH the file name below -- that covered
    # the page text. The name now only appears in the
    # Tooltip (<title>).
    ih = min(o.h * 0.58, o.h - 4)
    ik = min(ih * 0.52, o.w * 0.34)
    ih = ik / 0.52
    ix = max(2.0, min(o.w * 0.12, o.w - ik - 2))
    # VERTICALLY CENTRED in the box: measured on the original the icon sits at the top,
    # centred it would overlap the text line above; size stays as in
    # the original, only the position is centred.
    # the box is the free space the file gives the document.
    iy = max(0.0, (o.h - ih) / 2.0)
    r, f = 0.10 * ik, 0.34 * ik
    x2, y2 = ix + ik, iy + ih
    color = DOK_COLOR.get(endung, '#5a6472')
    bh = 0.26 * ih
    return [f'<title>{esc(title)}</title>'
            f'<rect x="{fmt(ix)}" y="{fmt(iy)}" width="{fmt(ik)}" height="{fmt(ih)}" '
            f'rx="{fmt(r)}" fill="#ffffff" stroke="#8d96a6" '
            f'stroke-width="{fmt(max(0.8, ik * 0.03))}"/>'
            # dog-ear: the cut corner top right
            f'<path d="M{fmt(x2 - f)},{fmt(iy)} H{fmt(x2 - r)} '
            f'A{fmt(r)},{fmt(r)} 0 0 1 {fmt(x2)},{fmt(iy + r)} V{fmt(iy + f)} Z" '
            f'fill="{color}" opacity="0.8"/>'
            f'<rect x="{fmt(ix)}" y="{fmt(y2 - bh)}" width="{fmt(ik)}" '
            f'height="{fmt(bh)}" fill="{color}"/>'
            f'<text x="{fmt(ix + ik / 2)}" y="{fmt(y2 - bh + bh * 0.76)}" '
            f'text-anchor="middle" font-family="Arial,Helvetica,sans-serif" '
            f'font-weight="bold" font-size="{fmt(bh * 0.72)}" fill="#ffffff">'
            f'{esc((endung or "doc").upper())}</text>']


# Audio widget: for an <Audio> element Easiteach draws a dark
# little box with a play circle and a progress bar -- NOT in the XML but
# the GUI of the format. Sizes/colours from the embedded page previews of the
# measured on a sample file (204x115 px, widget box 135x130):
# body 5.7 / 125x115 (rx 6) #232330
# circle centre (67.5 / 45) r 25, ring 10 wide #10101E
# triangle x 56..77, y 23..68 (points right) #D1D5E1
# Balken x 15..121, y 88..98 (10 hoch) #13131D
# marker 15 wide, moves with the play position #BBBDCA
# Everything as a share of the object box, so a differently sized widget
# mitskaliert.
AW = (135.0, 130.0)


def _audio(o):
    src = o.el.findtext('Source') or ''
    url = o.assets.audio_url(src)
    if not url:
        o.report['missing_images'].append(src)
        o.report['missing_audio'] = o.report.get('missing_audio', 0) + 1
        return []
    # One source = one <audio> element in the document (a1, a2...); the widget
    # refers to it only via the Id -- otherwise the 2 MB MP3 would sit there twice.
    quellen = o.report.setdefault('_audioquellen', {})
    aid = quellen.get(src)
    if aid is None:
        aid = f'a{len(quellen) + 1}'
        quellen[src] = aid
    o.report.setdefault('_audio_data', {})[aid] = (url, o.el.get('Loop') == 'True')
    o.report['audio'] = o.report.get('audio', 0) + 1
    auto = o.el.get('AutoPlay') == 'True'
    if auto:
        o.report['audio_auto'] = o.report.get('audio_auto', 0) + 1
    o.zusatz = (f' data-audio="{aid}"' + (' data-autoplay="1"' if auto else ''))

    kx, ky = o.w / AW[0], o.h / AW[1]
    cx, cy = 67.5 * kx, 45.0 * ky
    tx, ty, tw = 15.0 * kx, 88.0 * ky, 106.0 * kx
    th, nb = 10.0 * ky, 15.0 * kx
    return [
        f'<rect class="aw-box" x="{fmt(5 * kx)}" y="{fmt(7 * ky)}" '
        f'width="{fmt(125 * kx)}" height="{fmt(115 * ky)}" '
        f'rx="{fmt(6 * kx)}" fill="#232330"/>',
        f'<circle class="aw-ring" cx="{fmt(cx)}" cy="{fmt(cy)}" r="{fmt(25 * kx)}" '
        f'fill="none" stroke="#10101E" stroke-width="{fmt(10 * kx)}"/>',
        f'<polygon class="aw-play" points="{fmt(cx - 11.5 * kx)},{fmt(23 * ky)} '
        f'{fmt(cx - 11.5 * kx)},{fmt(68 * ky)} {fmt(cx + 9.5 * kx)},{fmt(45.5 * ky)}" '
        f'fill="#D1D5E1"/>',
        # Bar + marker in ONE group: that group is the sliding surface. The
        # hit area is taller than the bar (10 px cannot be hit with a finger)
        # and invisible.
        f'<g class="aw-bar">'
        f'<rect class="aw-hit" x="{fmt(tx)}" y="{fmt(ty - 7 * ky)}" '
        f'width="{fmt(tw)}" height="{fmt(th + 14 * ky)}" fill="#fff" '
        f'opacity="0"/>'
        f'<rect class="aw-track" x="{fmt(tx)}" y="{fmt(ty)}" width="{fmt(tw)}" '
        f'height="{fmt(th)}" fill="#13131D"/>'
        f'<rect class="aw-nub" x="0" y="{fmt(ty)}" width="{fmt(nb)}" '
        f'height="{fmt(th)}" fill="#BBBDCA"/>'
        f'</g>',
    ]


def _circle(o):
    # <Circle> is an ellipse element: width and height may differ.
    rx, ry = o.w / 2, o.h / 2
    return [f'<ellipse cx="{fmt(rx)}" cy="{fmt(ry)}" rx="{fmt(rx)}" ry="{fmt(ry)}" '
            f'fill="{o.fill}" {o.stroke}/>']


# RoundedRectangle carries NO geometry in the XML (only box + fill) -- the
# corner radius is part of the Easiteach shape. Measured on the original preview
# of `a sample page` (object 83.5 x 82.2 px, in the 204 px preview
# 16.6 px): the top two rows are inset by 2 px, from row 3 on full
# -> about 10 px radius = 0.12 of the shorter side. Only ONE object in all 19
# files, there is no second size to measure against.
ROUND_R = 0.12

# ColourKey: hard edge (False) or alpha ramp (True)? Decided via the comparison
# decided against the Easiteach preview.
WEICH = False


def _rounded_rect(o):
    r = ROUND_R * min(o.w, o.h)
    w, h = o.w, o.h
    d = (f'M{fmt(r)},0 L{fmt(w - r)},0 A{fmt(r)},{fmt(r)} 0 0 1 {fmt(w)},{fmt(r)} '
         f'L{fmt(w)},{fmt(h - r)} A{fmt(r)},{fmt(r)} 0 0 1 {fmt(w - r)},{fmt(h)} '
         f'L{fmt(r)},{fmt(h)} A{fmt(r)},{fmt(r)} 0 0 1 0,{fmt(h - r)} '
         f'L0,{fmt(r)} A{fmt(r)},{fmt(r)} 0 0 1 {fmt(r)},0 Z')
    return [f'<path d="{d}" fill="{o.fill}" {o.stroke} stroke-linejoin="round"/>']


def _polygon(o):
    d, pts = o.path_d()
    if not pts:
        return []
    return [f'<polygon points="{d}" fill="{o.fill}" {o.stroke} stroke-linejoin="round"/>']


# ------------------------------------------- Kartenstifte (CreativePen)
# `<CreativePen PenType="River|Rail|Road|DualCarriageRoad">` = a stroke in
# the shape of a map signature: the path is the CENTRE LINE, the stroke width
# (here 48) the band width. Before, the type fell into the polygon fallback and
# was drawn as a closed area (pink blobs on page 1).
# Look taken from the high-resolution screenshot
# (tests/material/the reference screenshot):
# River light blue band with white squiggle strokes
# Rail: grey band, two light rails + brown sleepers
# Road dark band with a white dashed centre line
# DualCarriageRoad two dark bands side by side, each with a white line
KARTENSTIFT = {
    'River':            dict(fill='#A9DCE6', border='#7FB9C6'),
    'Rail':             dict(fill='#C9CBCD', border='#9EA1A4'),
    'Road':             dict(fill='#2E2E2E', border='#151515'),
    'DualCarriageRoad': dict(fill='#2E2E2E', border='#151515'),
}


def _offset(pts, d):
    """Path offset sideways by `d` (normal per point, ends with edge tangent)."""
    out, n = [], len(pts)
    for i, (x, y) in enumerate(pts):
        if n < 2:
            return list(pts)
        if i == 0:
            tx, ty = pts[1][0] - x, pts[1][1] - y
        elif i == n - 1:
            tx, ty = x - pts[-2][0], y - pts[-2][1]
        else:
            tx, ty = pts[i + 1][0] - pts[i - 1][0], pts[i + 1][1] - pts[i - 1][1]
        L = math.hypot(tx, ty) or 1.0
        out.append((x - ty / L * d, y + tx / L * d))
    return out


def _ptstr(pts):
    return ' '.join(f'{fmt(x)},{fmt(y)}' for x, y in pts)


def _along(pts, spacing):
    """Points at spacing `abstand` along the path, with tangent."""
    rest, acc = spacing / 2.0, 0.0
    for i in range(len(pts) - 1):
        (x0, y0), (x1, y1) = pts[i], pts[i + 1]
        seg = math.dist((x0, y0), (x1, y1))
        if seg <= 0:
            continue
        d, tx, ty = rest, (x1 - x0) / seg, (y1 - y0) / seg
        while d <= seg:
            yield (x0 + tx * d, y0 + ty * d, tx, ty)
            d += spacing
        rest = d - seg


def _creative_pen(o):
    d, pts = o.path_d()
    if not pts or len(pts) < 2:
        return []
    typ = o.el.get('PenType') or 'River'
    op = KARTENSTIFT.get(typ) or KARTENSTIFT['River']
    b = max(6.0, o.s_width or 40.0)          # stripe width (measured: 48)
    o.report['card_pen'] = o.report.get('card_pen', 0) + 1
    # NO data-strich: card pens are cartography, not handwriting --
    # the eraser must not cut them.
    out = []
    if typ == 'DualCarriageRoad':
        # two bands, a light separator between them
        for page in (1, -1):
            center = _offset(pts, page * b * 0.26)
            bahn = _offset(center, b * 0.20) + _offset(center, -b * 0.20)[::-1]
            out.append(f'<polygon points="{_ptstr(bahn)}" fill="{op["fill"]}" '
                       f'stroke="{op["border"]}" stroke-width="2" stroke-linejoin="round"/>')
            out.append(f'<polyline points="{_ptstr(center)}" fill="none" stroke="#ffffff" '
                       f'stroke-width="{fmt(b * 0.075)}" '
                       f'stroke-dasharray="{fmt(b * 0.34)},{fmt(b * 0.40)}"/>')
    else:
        band = _offset(pts, b / 2) + _offset(pts, -b / 2)[::-1]
        out.append(f'<polygon points="{_ptstr(band)}" fill="{op["fill"]}" '
                   f'stroke="{op["border"]}" stroke-width="2" stroke-linejoin="round"/>')
        if typ == 'River':
            for page, ph in ((1, 0.0), (-1, 0.5)):
                linie = _offset(pts, page * b * 0.17)
                out.append(f'<polyline points="{_ptstr(linie)}" fill="none" '
                           f'stroke="#ffffff" stroke-width="{fmt(max(2.0, b * 0.055))}" '
                           f'stroke-dasharray="{fmt(b * 0.30)},{fmt(b * 0.55)}" '
                           f'stroke-dashoffset="{fmt(b * ph)}" stroke-linecap="round"/>')
        elif typ == 'Road':
            out.append(f'<polyline points="{_ptstr(pts)}" fill="none" stroke="#ffffff" '
                       f'stroke-width="{fmt(max(2.0, b * 0.09))}" '
                       f'stroke-dasharray="{fmt(b * 0.45)},{fmt(b * 0.55)}"/>')
        elif typ == 'Rail':
            for page in (1, -1):
                schiene = _offset(pts, page * b * 0.29)
                out.append(f'<polyline points="{_ptstr(schiene)}" fill="none" '
                           f'stroke="#EFEFEF" stroke-width="{fmt(max(2.0, b * 0.11))}"/>')
            for (x, y, tx, ty) in _along(pts, b * 0.95):
                nx, ny = -ty, tx
                h = b * 0.46
                out.append(f'<line x1="{fmt(x - nx * h)}" y1="{fmt(y - ny * h)}" '
                           f'x2="{fmt(x + nx * h)}" y2="{fmt(y + ny * h)}" '
                           f'stroke="#8B5A2B" stroke-width="{fmt(max(2.0, b * 0.16))}"/>')
    return out


def _bogenlaenge(pts):
    return sum(math.dist(pts[i], pts[i + 1]) for i in range(len(pts) - 1))


def _number(x):
    """Measured value as text: integer when integer, otherwise with up to
    TWO decimals and a comma (German notation).

    The Distometer shows decimals -- rounded to whole numbers a calibrated
    page was not readable (two lines of different length both showed
    "1 px"). Whole values stay whole ("3000 gzm"), fractional ones get
    decimals ("1,5 px")."""
    r = round(x, 2)
    if abs(r - round(r)) < 0.005:
        return str(int(round(r)))
    return f'{r:.2f}'.rstrip('0').rstrip('.').replace('.', ',')


def _dist_label(pts, faktor, unit, fs=18.0):
    """Label of a Distometer line.

    Measured on a sample file (format 1.7.1): the value is
    **arc length x page factor**, rounded to an integer, with the unit of the
    page behind it ("3000 gzm", "5737 gzm" -- 95.58 px x 31.3870596 = 3000.000;
    182.78 px x 31.3870596 = 5736.842). The factor sits in the XML as
    `<ScalingFactor Factor="…" Units="…"/>` and applies **per page**.
    **EVERY** measuring line carries a box. If the file has no unit, the unit
    is **px** (the value is then the arc length itself). The box is the only
    place where a unit can be set -- a click on the value resets the page
    scale, and all lines of the page follow (so they stay calibrated to each
    other). The box is white with a thin grey border, the text black and
    centred **above** the line."""
    if not pts or not faktor:
        return '', 0.0
    L = _bogenlaenge(pts)
    if L <= 0:
        return '', 0.0
    unit = unit or 'px'          # no unit in the file: pixels
    txt = f'{_number(L * faktor)} {unit}'
    # centre of the arc length and the tangent there
    h, acc, mx, my, tx, ty = L / 2.0, 0.0, pts[-1][0], pts[-1][1], 1.0, 0.0
    for i in range(len(pts) - 1):
        (x0, y0), (x1, y1) = pts[i], pts[i + 1]
        seg = math.dist((x0, y0), (x1, y1))
        if seg <= 0:
            continue
        if acc + seg >= h:
            k = (h - acc) / seg
            mx, my = x0 + (x1 - x0) * k, y0 + (y1 - y0) * k
            tx, ty = (x1 - x0) / seg, (y1 - y0) / seg
            break
        acc += seg
    # The box always sits VERTICALLY above the centre point ("centred above the
    # Linie"). A true normal would be wrong on steep lines --
    # otherwise the box would stand NEXT TO the line (noticed in the test case).
    bw = 0.58 * fs * len(txt) + 14.0
    bh = fs + 10.0
    cx = mx
    cy = my - (bh / 2 + 6)
    return (f'<g class="distlabel">'
            f'<rect x="{fmt(cx - bw / 2)}" y="{fmt(cy - bh / 2)}" '
            f'width="{fmt(bw)}" height="{fmt(bh)}" fill="#ffffff" '
            f'stroke="#9a9a9a" stroke-width="1"/>'
            f'<text x="{fmt(cx)}" y="{fmt(cy)}" text-anchor="middle" '
            f'dominant-baseline="central" font-family="Arial,Helvetica,sans-serif" '
            f'font-size="{fmt(fs)}" fill="#000000">{esc(txt)}</text></g>'), L


def _drawing(o):
    d, pts = o.path_d()
    if not pts:
        return []
    # `data-strich` marks strokes that come from the file for the eraser: the
    # used to erase ONLY hand-drawn ink (g.ink), not the
    # strokes of the file -- those could not be erased at all.
    o.zusatz += ' data-strich="1"'
    out = [f'<polyline points="{d}" fill="none" {o.stroke} stroke-linecap="round" '
           f'stroke-linejoin="round"/>']
    # Distometer: the line measures -- value from arc length x page scale.
    # `data-distlen` carries the arc length so that the JavaScript, when a
    # value changes, can reset the factor of the page and all other lines
    # recalculates with it (change 10.7 and the 4 changes too).
    if (o.el.get('PenType') or '') == 'Distometer':
        faktor, unit = o.report.get('_factor') or (None, '')
        lab, L = _dist_label(pts, faktor, unit)
        if lab:
            o.report['distometer'] = o.report.get('distometer', 0) + 1
            o.zusatz += f' data-distlen="{L:.4f}"'
            out.append(lab)
    return out


def _bbox_reach(p, d, w, h):
    """How far does one get from p in direction d until the object box ends?
    This lets the arrowhead length be derived from the data instead of
    guessing it: Easiteach counts the tip into the object dimensions."""
    best = None
    for coord, delta, limit in ((p[0], d[0], w), (p[1], d[1], h)):
        if abs(delta) < 1e-9:
            continue
        edge = 0.0 if delta < 0 else limit
        t = (edge - coord) / delta
        if t > 0 and (best is None or t < best):
            best = t
    return best


def _arrow_head(p, d, w, h, o):
    """Filled triangle at the line end. Returns (svg, point pointing inwards)."""
    # d points outwards (away from the shaft). The tip sits as far forward
    # as the object box reaches -- Easiteach counts it into the dimensions.
    reach = _bbox_reach(p, d, w, h) or 1.2 * o.s_width
    half = 0.625 * o.s_width
    nx, ny = -d[1], d[0]
    tip = (p[0] + d[0] * reach, p[1] + d[1] * reach)
    a = (p[0] + nx * half, p[1] + ny * half)
    b = (p[0] - nx * half, p[1] - ny * half)
    svg = (f'<polygon points="{fmt(tip[0])},{fmt(tip[1])} {fmt(a[0])},{fmt(a[1])} '
           f'{fmt(b[0])},{fmt(b[1])}" fill="{o.s_color}" stroke="none"/>')
    return svg, reach


def _line(o):
    """Line: Polyline + Pfeilspitzen. LineType sagt, wo Spitzen sitzen:
    UnbrokenStartArrow / UnbrokenEndArrow / BothArrows / Unbroken."""
    d, pts = o.path_d()
    if len(pts) < 2:
        return []
    lt = (o.el.get('LineType') or 'Unbroken')
    start_arrow = lt.endswith('StartArrow') or 'BothArrows' in lt
    end_arrow = lt.endswith('EndArrow') or 'BothArrows' in lt
    broken = lt.startswith('Broken')
    # Dotted (erste echte Werte in `a sample file`: LineType="DottedEndArrow"):
    # The dash style is ONLY in the name -- the `<Stroke>` carries no
    # StrokeDashArray. Length set relative to the stroke width as
    # WPF `DashStyles.Dot` (dot, gap 2x width), round caps so that a
    # dot also appears as a dot. No comparison image measurable: the lines
    # sit in groups with opacity 0 and are in no preview.
    dotted = 'Dotted' in lt

    # shaft first, tips above it afterwards -- otherwise the shaft pokes out of
    # the tip and the arrow looks like a stump.
    dd = ' '.join(f'{fmt(px)},{fmt(py)}' for px, py in pts)
    cap = 'butt' if (start_arrow or end_arrow) else 'round'
    stroke = f'stroke="{o.s_color}" stroke-width="{fmt(o.s_width)}"'
    if broken:
        stroke += ' stroke-dasharray="4,3"'
    elif dotted:
        cap = 'round'
        stroke += (f' stroke-dasharray="{fmt(0.01 * o.s_width)},'
                   f'{fmt(2 * o.s_width)}"')
    out = [f'<polyline points="{dd}" fill="none" {stroke} stroke-linecap="{cap}"/>']

    for arrow, first in ((start_arrow, True), (end_arrow, False)):
        if not arrow:
            continue
        p = pts[0] if first else pts[-1]
        q = pts[1] if first else pts[-2]
        vx, vy = p[0] - q[0], p[1] - q[1]
        ln = (vx * vx + vy * vy) ** 0.5 or 1.0
        svg, _ = _arrow_head(p, (vx / ln, vy / ln), o.w, o.h, o)
        out.append(svg)

    # connecting line: `LinkingLine="true"` means the line is attached to
    # two objects and follows them when they move (rubber band). The XML does NOT
    # name the partner (no target, no children -- measured: 0 references), so
    # the next 2D body is searched per endpoint. Rule:
    # stick up to 150 px distance, otherwise a free end. The anchor point is
    # stored as a share of the target box so JavaScript can recompute it.
    if (o.el.get('LinkingLine') or '') == 'true':
        boxen = o.report.get('_box') or {}
        own = o.el.get('Id')
        for schl, idx in (('a', 0), ('b', -1)):
            px, py = o.x + pts[idx][0], o.y + pts[idx][1]
            best = None
            for bid, (bx, by, bw, bh) in boxen.items():
                if bid == own or bw <= 0 or bh <= 0:
                    continue
                dx = max(bx - px, 0.0, px - (bx + bw))
                dy = max(by - py, 0.0, py - (by + bh))
                d = math.hypot(dx, dy)
                if d <= 150.0 and (best is None or d < best[0]):
                    best = (d, bid, bx, by, bw, bh)
            if best:
                _, bid, bx, by, bw, bh = best
                fx = (px - bx) / bw
                fy = (py - by) / bh
                o.zusatz += (f' data-link-{schl}="{bid}" '
                             f'data-link-{schl}f="{fx:.4f},{fy:.4f}"')
                o.report['linkingline'] = o.report.get('linkingline', 0) + 1
    return out


def _bubble(o):
    """SpeechBubble: body + long thin tail as ONE path (otherwise a seam)."""
    b = BUBBLE
    w, h = o.w, o.h
    bx, by = w * b['inset_x'], h * b['inset_y']
    bw, bh = w - 2 * bx, h * b['body_h']
    r = min(bw, bh) * b['radius']
    t1, t2 = w * b['tail_from'], w * b['tail_to']
    tipx, tipy = w * b['tip_x'], h * b['tip_y']
    d = (f'M{fmt(bx + r)},{fmt(by)} L{fmt(bx + bw - r)},{fmt(by)} '
         f'A{fmt(r)},{fmt(r)} 0 0 1 {fmt(bx + bw)},{fmt(by + r)} '
         f'L{fmt(bx + bw)},{fmt(by + bh - r)} '
         f'A{fmt(r)},{fmt(r)} 0 0 1 {fmt(bx + bw - r)},{fmt(by + bh)} '
         f'L{fmt(t2)},{fmt(by + bh)} L{fmt(tipx)},{fmt(tipy)} L{fmt(t1)},{fmt(by + bh)} '
         f'L{fmt(bx + r)},{fmt(by + bh)} '
         f'A{fmt(r)},{fmt(r)} 0 0 1 {fmt(bx)},{fmt(by + bh - r)} '
         f'L{fmt(bx)},{fmt(by + r)} '
         f'A{fmt(r)},{fmt(r)} 0 0 1 {fmt(bx + r)},{fmt(by)} Z')
    o.text_box = (bx, by, bw, bh)      # text sits in the body, not in the tail
    return [f'<path d="{d}" fill="{o.fill}" {o.stroke} stroke-linejoin="round"/>']


def _label(o):
    """Label: text + own font. Unlike shapes, `Fill` here is the TEXT COLOUR
    (black in the grid, red for the outsourced numbers).

    Numbers of a `<NumberLine>` are SKIPPED -- the line writes them itself
    (size and position measured)."""
    if o.el.get('Id') in (o.report.get('_nr_ids') or set()):
        return []
    txt = (o.el.findtext('Text') or '').strip()
    if not txt:
        return []
    f = o.el.find('Font')
    size = (num(f.get('Size'), 16) if f is not None else 16) * LABEL_FONT_SCALE
    style = (f.get('Style') or '').lower() if f is not None else ''
    name = (f.get('Name') or 'Arial') if f is not None else 'Arial'
    weight = 'bold' if 'bold' in style else 'normal'
    italic = 'italic' if 'italic' in style else 'normal'
    fill = o.fill if o.fill != 'none' else '#000000'
    # Set the width EXPLICITLY to the little box: Easiteach lets the text become
    # exactly as wide as the label. Without textLength the width depends on the
    # installierten Schrift (Arial fehlt z.B. unter Linux -> breitere Ersatz-
    # font -> text runs out of the box, and the centring fails).
    # 0.94 keeps the narrow margin the original preview shows.
    tl = o.w * LABEL_TEXT_WIDTH
    return [f'<text x="{fmt(o.w / 2)}" y="{fmt(o.h / 2)}" text-anchor="middle" '
            f'dominant-baseline="central" font-family="{name}" font-size="{fmt(size)}" '
            f'font-weight="{weight}" font-style="{italic}" fill="{fill}" '
            f'textLength="{fmt(tl)}" lengthAdjust="spacingAndGlyphs" '
            f'style="user-select:none">{esc(txt)}</text>']


def _number_grid(o):
    """NumberGrid: draws the cell grid. The numbers themselves are own Label
    objects (the GUIDs in <Children> point at them) and render as normal page
    elements. Only without children the grid writes the numbers itself
    (Start/Step)."""
    cols = int(num(o.el.get('ColumnNumbers'), 10)) or 10
    rows = int(num(o.el.get('RowNumbers'), 10)) or 10
    kids = [c for c in o.el.findall('Children') if (c.text or '').strip()]
    # Easiteach draws the grid as a grey area with white tiles
    # (grey joints, slightly rounded corners) -- not as lines on white.
    #
    # IMPORTANT: the tile size is NOT width/columns. The number labels of the
    # grid sit on a tighter lattice (here 54.82 instead of 56.67 steps);
    # so Easiteach leaves a margin. Whoever spreads the tiles over the full
    # width gets a drift that grows outwards (text moves inwards
    # relative to the tile). Therefore derive the lattice from the children.
    # The <Children> GUIDs of the grid are often stale in real files and
    # point nowhere. The labels themselves are reliable: all label objects
    # whose centre lies in the grid box form the cell lattice.
    # IMPORTANT: absolute page position. Labels sit in nested groups --
    # their Left/Top is group-local, and they are often not direct page
    # children (so not in page_els). Whoever ignores that draws the areas
    # offset by the group shift: in a sample file around
    # 8 px at the edges -- exactly the offset of the
    # the coloured marks (those are ABSOLUTE in the XML and are right).
    _abs = (o.report or {}).get('_abs') or {}
    def _page(e):
        return _abs.get(e.get('Id'), (num(e.get('Left')), num(e.get('Top'))))
    gx_box, gy_box = _page(o.el)
    labs = []
    for e in (o.page_els or []):
        if e.tag != 'Label':
            continue
        ax, ay = _page(e)
        cx = ax + num(e.get('Width')) / 2
        cy = ay + num(e.get('Height')) / 2
        if (gx_box - 2 <= cx <= gx_box + o.w + 2) and (gy_box - 2 <= cy <= gy_box + o.h + 2):
            labs.append((cx - gx_box, cy - gy_box))
    if len(labs) >= 2:
        cxs = [c[0] for c in labs]
        cys = [c[1] for c in labs]
        # division from the SPAN of the label centres (cell centre to cell centre),
        # but do NOT anchor at the leftmost label: label text boxes have
        # different widths, so the leftmost one is by chance
        # further left. Easiteach sets the grid CENTRED in the box --
        # measured on the original of a sample file: 35.4 px
        # margin left, 36.2 px right (symmetric), step 50.37/50.76 px.
        # Anchored at the leftmost label it would be 31.1 -> 4.3 px offset, which the
        # as an offset of the coloured marks (bars sit
        # ABSOLUTE and are therefore right).
        cw = (max(cxs) - min(cxs)) / (cols - 1) if cols > 1 else o.w / cols
        chh = (max(cys) - min(cys)) / (rows - 1) if rows > 1 else o.h / rows
        gx0 = (o.w - cols * cw) / 2
        gy0 = (o.h - rows * chh) / 2
    else:
        cw, chh = o.w / cols, o.h / rows
        gx0 = gy0 = 0
    inset = min(cw, chh) * 0.06
    out = [f'<rect x="0" y="0" width="{fmt(o.w)}" height="{fmt(o.h)}" '
           f'fill="#E2E2E2" stroke="none"/>']
    cells = []
    for j in range(rows):
        for i in range(cols):
            cells.append(f'<rect x="{fmt(gx0 + i * cw + inset)}" y="{fmt(gy0 + j * chh + inset)}" '
                         f'width="{fmt(cw - 2 * inset)}" height="{fmt(chh - 2 * inset)}" '
                         f'rx="{fmt(inset * 0.7)}" ry="{fmt(inset * 0.7)}" fill="#FFFFFF"/>')
    out.append(''.join(cells))
    # Write numbers yourself only when there are no label objects (otherwise
    # they would be drawn twice).
    if not labs and (o.el.get('HideNumbers') or 'false') == 'false':
        start = num(o.el.get('StartNumber'), 1)
        step = num(o.el.get('StepNumber'), 1)
        fs = min(o.w / cols, o.h / rows) * 0.34
        for j in range(rows):
            for i in range(cols):
                n = start + (j * cols + i) * step
                cx = o.w * (i + 0.5) / cols
                cy = o.h * (j + 0.5) / rows
                out.append(f'<text x="{fmt(cx)}" y="{fmt(cy)}" text-anchor="middle" '
                           f'dominant-baseline="central" font-family="Arial" '
                           f'font-size="{fmt(fs)}" font-weight="bold" fill="#000000">{n:g}</text>')
    return out


def _glyph(o):
    path = GLYPHS[o.tag]
    return [f'<g transform="scale({o.w / 100:.4f},{o.h / 100:.4f})">'
            f'<path d="{path}" fill="{o.fill}" {o.stroke}/></g>']


def _group(o):
    # Tool icons are groups of icon + label. In the XML the
    # text box OVERLAPS the icon (measured on `a sample file`: icon
    # 19.1..41.0, text from 32.7 -> the icon sat on the "z" of "zuruecksetzen",
    # In the original the text sits next to the symbol, so
    # the text box is pushed behind the icon -- only when it overlaps.
    # ONLY for tool groups (group carries a <Tool>): there the image is
    # the icon and the text the label. In `a sample page`, however,
    # a text sits over a large image (121.7 in 0..248.9) -- there
    # nothing may be moved.
    hat_tool = o.el.find('Behaviors/Tool') is not None
    images = [(float(c.get('Left') or 0), float(c.get('Width') or 0))
              for c in o.el if c.tag == 'Image'] if hat_tool else []
    for c in o.el:
        if c.tag != 'Text' or c.get('_nebenIcon'):
            continue
        left = float(c.get('Left') or 0)
        for bl, bw in images:
            if bl < left < bl + bw:
                c.set('Left', f'{bl + bw + 2:.4f}')
                c.set('_nebenIcon', '1')      # remember: shifted only once
                o.report['text_beside_icon'] = o.report.get('text_beside_icon', 0) + 1
                break
    out = []
    for child in o.el:
        if child.tag in ('Behaviors', 'ElementText', 'Size', 'ScalingFactor'):
            continue
        # Draw GEOMETRY only. Effect and animation nodes (e.g.
        # InvertColourEffect as a direct child, VibrateAnimation) are no
        # drawing objects -- before, they were reported as "not supported"
        # reported, although effects_of evaluates (counts) them correctly.
        zeichnen = (child.tag in SHAPES
                    or bool(child.get('Points') or child.get('PointsAsString')))
        if not zeichnen:
            continue
        out.append(element_svg(child, o.assets, o.report, o.by_id, o.page_els, o.profile))
    return out


def _four(s, default=0.0):
    """WPF dimension string "l,t,r,b" (left, top, right, bottom) -> 4 numbers."""
    v = [num(x, default) for x in (s or '').split(',') if x.strip() != '']
    while len(v) < 4:
        v.append(v[-1] if v else default)
    return v[:4]


def table_to_html(o):
    """<Table>: Easiteach tables (place-value charts) are FlowDocuments with
    an XAML <Table>. The cells become HTML (foreignObject) so the text is set
    like any other text; the geometry sits in the cell attributes.

    Derived from the format:
    * Columns without <TableColumn Width> are EQUALLY WIDE. Evidence: table
      502.1 px wide, 6 columns, 5 px PagePadding + 1 px margin each ->
      81.7 px per column = 16 px in the 256 px preview (measured there: 16).
      Likewise 7 columns in 506.1 px -> 70.6 px (measured 14 px = 70).
    * The header row is ONE text line high (natural height from the font);
      the empty rows below share the rest of the object height -- Easiteach
      stretches the table to the object box (guide lines reach the bottom).
    * Cell frames come from BorderThickness/BorderBrush, areas from Background.
      The 0.5 px thin inner edges give visible grey lines in Easiteach; the
      browser draws them exactly like that.
    * Leading spaces of the header texts ("    ZT") are content (xml:space=
      preserve) and are kept with white-space:pre."""
    content = o.el.find('Content')
    xml = content.text if content is not None else ''
    if not xml:
        return '', ''
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        return '', ''
    tab = root.find(XAML + 'Table')
    if tab is None:
        tab = next(root.iter(XAML + 'Table'), None)
    if tab is None:
        return '', ''

    inherit = ('FontFamily', 'FontSize', 'Foreground', 'FontWeight', 'FontStyle')
    doc = {k: root.get(k) for k in inherit}
    pl, pt, pr, pb = _four(root.get('PagePadding'))
    ml, mt, mr, mb = _four(tab.get('Margin'))
    pad_css = f'padding:{fmt(pt)}px {fmt(pr)}px {fmt(pb)}px {fmt(pl)}px;'
    avail_w = max(o.w - pl - pr - ml - mr, 1.0)
    avail_h = max(o.h - pt - pb - mt - mb, 1.0)

    rows = list(tab.iter(XAML + 'TableRow'))
    if not rows:
        return '', ''
    spanned = [sum(int(num(c.get('ColumnSpan'), 1) or 1) for c in r.findall(XAML + 'TableCell'))
               for r in rows]
    ncols = max(spanned) or 1
    cols = [num(c.get('Width')) for c in tab.iter(XAML + 'TableColumn')]
    cols = [c for c in cols if c > 0]
    if len(cols) != ncols:
        cols = [avail_w / ncols] * ncols

    # Natural line heights: only rows with text have one.
    nat = []
    for r in rows:
        fs, hat_text, pad_v, bd_v = 0.0, False, 0.0, 0.0
        for c in r.findall(XAML + 'TableCell'):
            cctx = dict(doc)
            cctx.update({k: c.get(k) for k in inherit if c.get(k)})
            pv = _four(c.get('Padding'))
            bv = _four(c.get('BorderThickness'))
            pad_v = max(pad_v, pv[1] + pv[3])
            bd_v = max(bd_v, bv[1] + bv[3])
            for p in c.iter(XAML + 'Paragraph'):
                if ''.join(p.itertext()).strip():
                    hat_text = True
                    pctx = dict(cctx)
                    pctx.update({k: p.get(k) for k in inherit if p.get(k)})
                    fs = max(fs, num(pctx.get('FontSize'), 0))
        if not hat_text:
            nat.append(0.0)
            continue
        fs = fs or num(doc.get('FontSize'), 24.0)
        nat.append(fs * TEXT_FONT_SCALE * TABLE_LINE + pad_v + bd_v)
    # Outer edges: with border-collapse:collapse HALF of the top
    # frame of the first and of the bottom frame of the last row lies OUTSIDE
    # the table height. Measured on `a sample file` (3 empty rows,
    # frame 6): table 534.8 instead of 528.7 = exactly 2 x 3 px. Without the deduction
    # the table runs out of the object box at the bottom.
    def _border_v(row, edge):
        return max((_four(c.get('BorderThickness'))[edge]
                    for c in row.findall(XAML + 'TableCell')), default=0.0)
    outer = (_border_v(rows[0], 1) + _border_v(rows[-1], 3)) / 2.0
    rest = avail_h - sum(nat) - outer
    empty = [i for i, h in enumerate(nat) if h <= 0]
    if rest > 0 and empty:                 # remaining space spread over the empty rows
        for i in empty:
            nat[i] = rest / len(empty)
    else:                                 # no empty row: natural height
        empty = []
        # WITHOUT an empty row the outer frame has to be deducted: with
        # `border-collapse` half the outer edge counts ADDITIONALLY to the
        # line height. Measured on the 2x3 table from `one sample` (frame 6/3 px,
        # target 79.2): rendered 85.6 = target + 6.4; with 3 px deducted per row
        # exactly 79.6. With tables WITH an empty row it already fits, because there
        # `outer` enters `rest` (regression `jesu`/`zt1m` unchanged).
        if outer > 0 and sum(nat) + outer > avail_h:
            _ab = outer / len(rows)
            nat = [max(h - _ab, 1.0) for h in nat]

    fs_doc = num(doc.get('FontSize'), 24.0) * TEXT_FONT_SCALE
    fam = doc.get('FontFamily') or 'Arial'
    out = [f'<table style="border-collapse:collapse;table-layout:fixed;'
           f'width:{fmt(sum(cols))}px;height:{fmt(sum(nat))}px;'
           f'margin:{fmt(mt)}px {fmt(mr)}px {fmt(mb)}px {fmt(ml)}px;'
           f'font-family:{font_stack(fam)};font-size:{TEXT_BASE:g}px;'
           f'line-height:{fmt(TABLE_LINE)}">'
           '<colgroup>' + ''.join(f'<col style="width:{fmt(c)}px">' for c in cols)
           + '</colgroup>']
    for r, h in zip(rows, nat):
        out.append(f'<tr style="height:{fmt(h)}px">')
        for c in r.findall(XAML + 'TableCell'):
            cctx = dict(doc)
            cctx.update({k: c.get(k) for k in inherit if c.get(k)})
            cl, ct, cr, cb = _four(c.get('Padding'))
            bl, bt, br, bb = _four(c.get('BorderThickness'))
            style = (f'padding:{fmt(ct)}px {fmt(cr)}px {fmt(cb)}px {fmt(cl)}px;'
                     f'white-space:pre;vertical-align:top;overflow:hidden;border-style:solid;'
                     f'border-width:{fmt(bt)}px {fmt(br)}px {fmt(bb)}px {fmt(bl)}px;')
            brush = c.get('BorderBrush')
            if brush:
                style += f'border-color:{wpf_color(brush)};'
            bg = c.get('Background')
            if bg and wpf_color(bg) != 'none':
                style += f'background:{wpf_color(bg)};'
            span = int(num(c.get('ColumnSpan'), 1) or 1)
            attr = f' colspan="{span}"' if span > 1 else ''
            txt = ''.join(_para_html(p, cctx, root, leerzeilen=False)
                          for p in c.iter(XAML + 'Paragraph'))
            out.append(f'<td{attr} style="{style}">{txt}</td>')
        out.append('</tr>')
    out.append('</table>')
    return ''.join(out), pad_css


# outline of the reproduced X-ray device (colour/width as in the original:
# strong blue, thick edge). Calibratable, a matter of taste.
# geometry MEASURED on two files of the same original with differently
# sized device (box 150.13 and 378.76). Slope test of the two
# ring diameters: 1.0016 -- so proportional to the box, axis intercept
# -35.1. A proportional factor is ruled out (it would give 0.84 and 0.94):
# ring outside = box - XRAY_INSET (17.5 px per edge, FIXED)
# Ring width = XRAY_STROKE (11 px, FIXED, does NOT scale)
# opening = box - XRAY_INSET - 2*Stroke (28.5 px per edge)
XRAY_INSET = float(os.environ.get('ETNG_XRAY_INSET', '35'))
XRAY_STROKE = float(os.environ.get('ETNG_XRAY_STROKE', '11'))
XRAY_COLOR = os.environ.get('ETNG_XRAY_COLOR', '#1F7AC0')
# Distometer icon: double arrow (as in the Easiteach palette),
# in red -- the measuring pen writes red.
DIST_SVG = ('<svg viewBox="0 0 24 24" width="14" height="14" aria-hidden="true">'
            '<path d="M4 12h16M8 8l-4 4 4 4M16 8l4 4-4 4" fill="none" '
            'stroke="#d40000" stroke-width="2.2" stroke-linecap="round" '
            'stroke-linejoin="round"/></svg>')
# Red pen as the bar icon for Distometer files: one red pen is
# enough, more would look cluttered.
PEN_SVG = ('<svg viewBox="0 0 24 24" width="14" height="14" aria-hidden="true">'
             '<path d="M3 21l3.5-1 11-11-2.5-2.5-11 11z" fill="#d40000"/>'
             '<path d="M16.5 4.5l3 3 1.2-1.2a1.6 1.6 0 0 0 0-2.3l-.7-.7a1.6 1.6 0 0 0-2.3 0z" '
             'fill="#d40000"/></svg>')


def _xray(o):
    """XrayWidget: movable window onto an x-ray layer.

    The format holds everything needed: `XrayShapeValue` (circle or angular),
    `LockStateValue` (how it may be moved) and the layer itself via
    `VisionLayerValue` of the objects. No buttons on the device: with two
    layers (one hidden) there is nothing to switch. Only the window with its
    outline."""
    shape = (o.el.get('XrayShapeValue') or 'Rectangle')
    layer = o.report.get('_xray_id')
    w, h = o.w, o.h
    rund = shape.lower().startswith('circle')
    # Ring tip sits CENTRED in the outline: this way outside and
    # opening hit the two measured values.
    cx, cy = w / 2, h / 2
    a_outer = XRAY_INSET / 2                      # inset of the ring
    a_inner = a_outer + XRAY_STROKE               # inset of the opening
    r_center = min(w, h) / 2 - a_outer - XRAY_STROKE / 2
    if rund:
        r_in = r_center - XRAY_STROKE / 2
        form = f'<circle cx="{fmt(cx)}" cy="{fmt(cy)}" r="{fmt(r_in)}"/>'
        kontur = (f'<circle cx="{fmt(cx)}" cy="{fmt(cy)}" r="{fmt(r_center)}" '
                  f'fill="none" stroke="{XRAY_COLOR}" '
                  f'stroke-width="{fmt(XRAY_STROKE)}"/>')
    else:
        form = (f'<rect x="{fmt(a_inner)}" y="{fmt(a_inner)}" '
                f'width="{fmt(w - 2 * a_inner)}" height="{fmt(h - 2 * a_inner)}"/>')
        kontur = (f'<rect x="{fmt(a_outer + XRAY_STROKE / 2)}" '
                  f'y="{fmt(a_outer + XRAY_STROKE / 2)}" '
                  f'width="{fmt(w - 2 * (a_outer + XRAY_STROKE / 2))}" '
                  f'height="{fmt(h - 2 * (a_outer + XRAY_STROKE / 2))}" '
                  f'fill="none" stroke="{XRAY_COLOR}" '
                  f'stroke-width="{fmt(XRAY_STROKE)}"/>')
    layers = o.report.get('_xray_layers') or []
    start = layers[0][1] if layers else layer
    out = []
    if start:
        # The clip is in device coordinates, the layer content in
        # page coordinates -- the counter-translation keeps it fixed to the page
        # while the window moves (the JS follows during dragging).
        cid = 'xrayclip-' + (o.el.get('Id') or 'x')
        inhalt = o.report.get('_xray_content') or []
        if inhalt:
            # Multi-layer case: the clip is in PAGE coordinates (the
            # layer groups are brought to page position with translate(-x,-y)),
            # otherwise it cuts away the content. The JS moves the
            # clip along when dragging (data-cx/data-cy).
            if rund:
                form_p = (f'<circle cx="{fmt(o.x + cx)}" cy="{fmt(o.y + cy)}" '
                          f'r="{fmt(r_in)}"/>')
            else:
                form_p = (f'<rect x="{fmt(o.x + a_inner)}" y="{fmt(o.y + a_inner)}" '
                          f'width="{fmt(w - 2 * a_inner)}" '
                          f'height="{fmt(h - 2 * a_inner)}"/>')
            out.append(f'<clipPath id="{cid}" clipPathUnits="userSpaceOnUse">'
                       f'{form_p}</clipPath>')
        else:
            out.append(f'<clipPath id="{cid}" clipPathUnits="userSpaceOnUse">{form}</clipPath>')
        # NO own area fill in the window (reported: black
        # fill on white ground): what the layer does not show there
        # stays the page background -- it shines through. (Before,
        # rectangle=SVG black without fill, circle=#FFFFFF: both ingredients.)
        if inhalt:
            # Multi-layer case: all layers stand DIRECTLY in the device (only the
            # first visible). A <use> is ruled out -- foreignObject in the
            # <use> clone does not render, so the labels were missing.
            # The clip hangs on THIS group (page coordinates).
            e = [f'<g class="xrayinhalt" clip-path="url(#{cid})" '
                 f'data-cx="{fmt(cx)}" data-cy="{fmt(cy)}" '
                 f'transform="translate({fmt(-o.x)},{fmt(-o.y)})">']
            for k, (name, sid, mark) in enumerate(inhalt):
                e.append(f'<g class="xrayebene" data-schicht="{sid}" '
                         + ('' if k == 0 else 'style="display:none"') + '>'
                         + mark + '</g>')
            e.append('</g>')
            out.append(''.join(e))
        else:
            out.append(f'<g clip-path="url(#{cid})">'
                       f'<use class="xrayinhalt" href="#{start}" '
                       f'transform="translate({fmt(-o.x)},{fmt(-o.y)})"/></g>')
    # Buttons only with MORE THAN TWO layers; they sit at the ring as in
    # the original preview: small discs, centred, close together.
    # original preview: small discs at the bottom of the ring, centred, close
    # side by side, the active one filled. Dimensions are set, not measured
    # -- the marks are only 3-4 px in the 204 px preview.
    if len(layers) > 2:
        knr = 8.5                                   # Scheibenradius
        kst = 23.0                                  # spacing of the centres
        yk = ((cy + r_center + XRAY_STROKE / 2 + 7) if rund
              else (h - 14))
        x0 = cx - (len(layers) - 1) * kst / 2
        parts = []
        for k, (name, sid) in enumerate(layers):
            # ATTENTION: do NOT write the colour as an attribute per state -- otherwise
            # the mark of the START state would stay blue when toggling (the
            # attribute does not win against CSS, but it stays). Both
            # states are handled by the rule `.xrayknopf(.aktiv)`.
            an = ' aktiv' if k == 0 else ''
            parts.append(
                f'<g class="xrayknopf{an}" data-xrknopf="{sid}" '
                f'transform="translate({fmt(x0 + k * kst)},{fmt(yk)})">'
                f'<title>{esc(name)}</title>'
                f'<circle r="{fmt(knr)}" fill="#aebfcd"/></g>')
        out.append('<g class="xrayknoepfe">' + ''.join(parts) + '</g>')
    out.append(kontur)
    return out


def _table(o):
    """Table: frames/areas and text come from table_to_html()."""
    html_, pad = table_to_html(o)
    if html_:
        o.text_html, o.pad_css, o.full_box = html_, pad, True
    return []


def _text(o):
    """Text box: area + FRAME, above it the text (foreignObject).

    The <Stroke> of a <Text> is the frame of the box -- not the text colour
    (that sits in the FlowDocument as Foreground). Evidence: the "next" sign
    in a sample file (pages 5-7) carries Stroke #FF000000 width 6,
    BackgroundFill #00FFFFFF, and the Easiteach preview shows exactly a 6 px
    frame around the text: in the 204 px preview rows 102-113 / columns
    175-199 -> page 878..999 x 512..567, i.e. congruent with the object box
    (874.3/512.4 / 126.3x57.9) and the stroke width inside. No corner
    rounding (row 102 is black throughout)."""
    out = []
    bg = o.el.get('BackgroundFill')
    if bg and wpf_color(bg) != 'none':
        out.append(f'<rect x="0" y="0" width="{fmt(o.w)}" height="{fmt(o.h)}" '
                   f'fill="{wpf_color(bg)}"/>')
    if o.s_width > 0 and o.s_color != 'none':
        o.report['text_frame'] = o.report.get('text_frame', 0) + 1
        # The frame lies INSIDE (WPF draws the stroke centred on the edge):
        # the text must be inset by half the stroke width, otherwise it sticks
        # against the frame: body text keeps a margin to the box border in
        # the original, the browser does not; 12 px frame here.
        r = o.s_width / 2.0
        bx, by, bw, bh = o.text_box
        o.text_box = (bx + r, by + r, max(1.0, bw - 2 * r), max(1.0, bh - 2 * r))
        out.append(f'<rect x="0" y="0" width="{fmt(o.w)}" height="{fmt(o.h)}" '
                   f'fill="none" stroke="{o.s_color}" '
                   f'stroke-width="{fmt(o.s_width)}"/>')
    return out          # the text itself comes from ElementText/Content


# --------------------------------------------------------------------- Lineal
# <Ruler> is the universal Easiteach tool. The XML carries ONLY geometry
# (Left/Top/W/H, RotateAngle) -- scale and handles are widget parts.
# calibration: high-resolution screenshot (two-row scale mm / 0.5 / cm,
# digits, zero point 34 px behind the edge, grip 75 px at 45 px from the right
# end) + calibration file with 7 angles (storage form = rotation about the box
# centre, as element_svg writes it anyway). Easiteach has no calibration:
# the squared paper was fitted to the ruler (2 squares = 1 cm) -- so
# the ruler runs with a fixed scale and the paper aligns to it.
RULER_CM = 50.0        # 50 px = 1 cm (measured in both files)
RULER_X0 = 34.0        # zero point ("0" mark) from the left edge
RULER_GW = 45.0        # grip centre from the right end
RULER_GR = 37.0        # Griff-Radius
RULER_PY = 10.0        # "top 0": pivot of the grip (middle of the top stroke)


def _ruler_arrow(x, y, right=True):
    """A horizontal arrow (length handle), 15 px long."""
    # shaft 8.5 = stroke width of the rotation arrows: handles must not
    # be thinner than the rotation symbols.
    d = (f'M{fmt(x)},{fmt(y - 4.25)} L{fmt(x + 9)},{fmt(y - 4.25)} '
         f'L{fmt(x + 9)},{fmt(y - 6.5)} L{fmt(x + 15)},{fmt(y)} '
         f'L{fmt(x + 9)},{fmt(y + 6.5)} L{fmt(x + 9)},{fmt(y + 4.25)} '
         f'L{fmt(x)},{fmt(y + 4.25)} Z')
    if not right:
        return (f'<path class="rspfeil" d="{d}" '
                f'transform="translate({fmt(2 * x)},0) scale(-1,1)" '
                'fill="#D9DFEC"/>')
    return f'<path class="rspfeil" d="{d}" fill="#D9DFEC"/>'


def _ruler_arc(cx, cy, r, a0, a1):
    """Curved arrow about (cx|cy) with the tip at the end (degrees, y down)."""
    ra0, ra1 = math.radians(a0), math.radians(a1)
    x0, y0 = cx + r * math.cos(ra0), cy + r * math.sin(ra0)
    x1, y1 = cx + r * math.cos(ra1), cy + r * math.sin(ra1)
    sweep = 1 if a1 > a0 else 0
    large = 1 if abs(a1 - a0) > 180 else 0      # a0/a1 are in degrees
    d = f'M{fmt(x0)},{fmt(y0)} A{fmt(r)},{fmt(r)} 0 {large} {sweep} {fmt(x1)},{fmt(y1)}'
    tx, ty = ((-math.sin(ra1), math.cos(ra1)) if sweep
              else (math.sin(ra1), -math.cos(ra1)))
    nx, ny = math.cos(ra1), math.sin(ra1)
    b1 = (x1 + nx * 7, y1 + ny * 7)
    b2 = (x1 - nx * 7, y1 - ny * 7)
    tip = (x1 + tx * 11.5, y1 + ty * 11.5)
    spitze = (f'M{fmt(b1[0])},{fmt(b1[1])} L{fmt(tip[0])},{fmt(tip[1])} '
              f'L{fmt(b2[0])},{fmt(b2[1])} Z')
    # NOT a thin line-arrow: the original shows a thick,
    # filled curve with a large square arrowhead.
    return (f'<path class="rbogen" d="{d}" fill="none" stroke="#D9DFEC" '
            f'stroke-width="8.5" stroke-linecap="butt"/>'
            f'<path d="{spitze}" fill="#D9DFEC"/>')


def _ruler(o):
    """Easiteach ruler: semi-transparent body, two-row scale (mm/0.5/cm +
    digits), grip disc with the original handles: <-> = length, both curved
    arrows = rotate about the "upper 0". The diamond at the bottom left is
    only drawn along -- its purpose is unknown."""
    w, h = o.w, o.h
    C, X0, GW, GR = RULER_CM, RULER_X0, RULER_GW, RULER_GR
    p = [f'<rect class="rpill" x="0" y="0" width="{fmt(w)}" height="{fmt(h)}" '
         f'rx="{fmt(h / 2)}" fill="#D7DBE4" fill-opacity="0.55"/>']
    # --- Skala zweireihig: mm (9 px), 0,5 cm (14 px), cm (21 px) + cm-Ziffer
    lin, zif = [], []
    grenze = w - GW - GR - 6          # the scale ends behind the grip
    n = 0
    while X0 + n * C <= grenze:
        xm = X0 + n * C
        for k in range(10):
            x = xm + k * C / 10
            if k and x > grenze:
                break
            ln = 21 if k == 0 else (14 if k == 5 else 9)
            lin.append(f'<line x1="{fmt(x)}" y1="2" x2="{fmt(x)}" y2="{fmt(2 + ln)}"/>')
            lin.append(f'<line x1="{fmt(x)}" y1="{fmt(h - 2)}" x2="{fmt(x)}" '
                       f'y2="{fmt(h - 2 - ln)}"/>')
        zif.append(f'<text x="{fmt(xm)}" y="34">{n}</text>')
        zif.append(f'<text x="{fmt(xm)}" y="{fmt(h - 20)}">{n}</text>')
        n += 1
    p.append('<g class="rskala">'
             f'<g stroke="#3B4350" stroke-width="1.5" fill="none">{"".join(lin)}</g>'
             '<g fill="#2E3540" font-family="Arial,Helvetica,sans-serif" font-size="14" '
             f'font-weight="bold" text-anchor="middle" style="user-select:none">{"".join(zif)}</g>'
             '</g>')
    # --- handle disc: four grip areas (pie slices, tappable)
    gx, gy, r = w - GW, h / 2, GR
    # grip as its OWN group: when dragging the length it moves along (the graphic
    # is built for the width drawn at load time).
    p.append('<g class="rgrip">')
    p.append(f'<circle cx="{fmt(gx)}" cy="{fmt(gy)}" r="{fmt(r)}" fill="#49536B"/>')
    for (x1, y1, x2, y2, kind) in (
            (gx, gy - r, gx + r, gy, 'rlin'),
            (gx + r, gy, gx, gy + r, 'rlin'),
            (gx, gy + r, gx - r, gy, ''),
            (gx - r, gy, gx, gy - r, 'laenge')):
        seg = (f'M{fmt(gx)},{fmt(gy)} L{fmt(x1)},{fmt(y1)} '
               f'A{fmt(r)},{fmt(r)} 0 0 1 {fmt(x2)},{fmt(y2)} Z')
        p.append(f'<path d="{seg}" fill="transparent"'
                 + (f' data-griff="{kind}"' if kind else '') + '/>')
    p.append(f'<path d="M{fmt(gx - r)},{fmt(gy)} H{fmt(gx + r)} '
             f'M{fmt(gx)},{fmt(gy - r)} V{fmt(gy + r)}" stroke="#3A4257" '
             'stroke-width="1.5" fill="none" pointer-events="none"/>')
    p.append(f'<circle cx="{fmt(gx)}" cy="{fmt(gy)}" r="{fmt(r)}" fill="none" '
             'stroke="#9AA6BC" stroke-width="2.5" pointer-events="none"/>')
    # Two rotation handles, direction as in the original: top from 3 o'clock to
    # the tip at ~11 o'clock (counter-clockwise), bottom likewise to ~5 o'clock.
    # The diamond (bottom left) is dropped: purpose unknown, the
    # "just leave it out" -- a move handle is not needed.
    sym = [_ruler_arrow(gx - 17, gy - 13, right=False),
           _ruler_arrow(gx - 17, gy - 13, right=True),
           _ruler_arc(gx, gy, r * 0.60, -8, -70),
           _ruler_arc(gx, gy, r * 0.60, 8, 70)]
    p.append('<g pointer-events="none">' + ''.join(sym) + '</g>')
    p.append('</g>')
    return p


# ---------------------------------------------------- Addons (one sample)
# The Easiteach add-ons are tools with their OWN XML elements in the page.
# Source: the add-on catalogue `a test file` (17 pages, one
# add-on each) and `a test file` (4 callipers + compass in action).
# ALL dimensions below are measured on the screen photos
# (`the screen captures`), not estimated:
#
# Set square: triangle 1458x730 px in the image, box 642.86x321.43
# -> factor 2.27. Tick spacing on the hypotenuse 11.17 px = 4.92 logical
# px = 1 mm; long mark 113.5 px = 50.0 px = 1 cm. So the same calibration
# applies as for the ruler (50 px = 1 cm). The degree numbers run along
# BOTH legs from the corner (0 / 180) to the tip (90), two rows,
# step 10 degrees; the 1-2-3 lines sit at centimetre spacing.
# Zahlenlinie (21.11.22): Balken #6EA936 (110,169,54), 6,5 px dick, Ticks
# ~7 px down, tips at both ends; support points (i+1)*W/(N+1)
# (measured: 984/22 = 44.73 at 20 steps).
# Calliper: jaws are FIXED 54 px wide (even when the
# object is pulled wider -- only the bar grows), their outer edge
# sits at offset+46. Four readings (10 / 10 / 258 / 35.2 mm) give
# value(mm) = (RightOffset - LeftOffset) - 108, so 1 px = 1 mm and
# 108 = twice the jaw width. At 0 the jaws touch
# (Paletten-Icon zeigt "0mm").
# Compass: circle centre = box centre, radius = W/2. The
# needle tip sits at the box centre, the pen at the left box edge;
# the drawn arc is its own <Drawing> and comes for free.
#
# What is NOT here is deliberate: the Easiteach button clusters (rotate,
# mirror, gear) are replaced by own handles as with the ruler
#. Stage A only draws; dragging the measuring arm,
# jaws and compass pen follow in stage B.

ADDON_STROKE = '#7A8494'
ADDON_BODY = '#EFF2F7'
ADDON_INK = '#2E3540'
GEODREIECK_CM = 50.0                 # 1 cm = 50 px (ruler calibration)
CALLIPER_JAW = 54.0                  # Backenbreite (fest)
CALLIPER_EDGE = 46.0                # outer edge of the jaw from the object origin
CALLIPER_NULL = 2 * CALLIPER_JAW     # 108 -> both jaws together = 0 mm
# Tools that have to be CREATED: they need rotation/scaling handles and a
# pen, otherwise they cannot be used.
SIGN_TOOLS = {'SetSquare', 'HalfProtractor', 'FullProtractor',
                     'Calliper', 'Compass'}


def addon_number(v):
    """Number like Easiteach: whole stays whole, otherwise two decimals."""
    if abs(v - round(v)) < 0.005:
        return str(int(round(v)))
    return f'{v:.2f}'.rstrip('0').rstrip('.').replace('.', ',')


def addon_mm(v):
    """Millimetres like Easiteach: ONE decimal, ",0" is dropped.

    Proven on the four callipers of a test file: 118 -> "10", 365.759 ->
    "258", 155.874 -> "35.2". Our computation gives 257.8 for the third --
    Easiteach rounds there to whole millimetres (0.2 mm difference, i.e. the
    display, not the geometry). We keep one decimal so that a fractional value
    does not look like a smooth one."""
    s = f'{v:.1f}'.replace('.', ',')
    return s[:-2] if s.endswith(',0') else s


def _nr_line(o):
    """Number line: green bar with tips and ticks under each step.

    In real files the numbers are their own <Label> objects (the GUIDs in
    <Children> point at them) and are rendered as page elements. Only when
    there are no labels does the line write the numbers itself."""
    W, H = o.w, o.h
    start = num(o.el.get('Start'), 0.0)
    end = num(o.el.get('End'), 10.0)
    step = num(o.el.get('Step'), 1.0) or 1.0
    n = int(round((end - start) / step))
    if n <= 0 or W <= 0:
        return []
    y = H * 0.643                    # bar centre (measured 47.9..54.9 at H=80)
    th = max(3.0, H * 0.081)         # 6.5 px at H = 80
    sp = max(4.0, H * 0.075)         # Pfeilspitze
    xs = [(i + 1) * W / (n + 1.0) for i in range(n + 1)]
    x0, x1 = xs[0], xs[-1]
    g = '#6EA936'
    p = [f'<path d="M{fmt(x0 - sp)},{fmt(y)} L{fmt(x0)},{fmt(y - th / 2)} '
         f'L{fmt(x1)},{fmt(y - th / 2)} L{fmt(x1 + sp)},{fmt(y)} '
         f'L{fmt(x1)},{fmt(y + th / 2)} L{fmt(x0)},{fmt(y + th / 2)} Z" '
         f'fill="{g}"/>']
    tick = [f'<line x1="{fmt(x)}" y1="{fmt(y + th / 2)}" x2="{fmt(x)}" '
            f'y2="{fmt(y + th / 2 + H * 0.09)}"/>' for x in xs]
    p.append(f'<g stroke="{g}" stroke-width="{fmt(max(1.4, th * 0.28))}">'
             + ''.join(tick) + '</g>')
    # The line writes the numbers ITSELF. The `<Label>` children of the file
    # are skipped for that (report['_nr_ids']): rendered as a label
    # they were 24 px tall (font 18 pt x 4/3) and reached into the bar --
    # (the numbers must sit exactly under the strokes).
    hidden = (o.el.get('HideNumbers') or 'false').lower() == 'true'
    if not hidden:
        txt = [f'<text x="{fmt(x)}" y="{fmt(y + th / 2 + H * 0.235)}">'
               f'{esc(addon_number(start + i * step))}</text>'
               for i, x in enumerate(xs)]
        p.append('<g fill="#000000" font-family="Arial,Helvetica,sans-serif" '
                 f'font-size="{fmt(H * 0.22)}" font-weight="bold" '
                 'text-anchor="middle" style="user-select:none">'
                 + ''.join(txt) + '</g>')
    return p


def _bruchzahl(o):
    """Fractions: numerator, bar, denominator in a light box.

    The device has its own **frame** (light fill, thin grey border), the
    fraction bar is **thick** and **narrow**. Earlier the frame was missing and
    the bar was thin and wide.

    Dimensions counted on the photo (image 234x444, frame outside 126x336 px):
    margin 3 px = 1.15 logical (i.e. 1), fill #F7F7F7 (top white, bottom
    #F4F4F4 -- mean), border #BBBBBB..#CCCCCC (i.e. #C9C9C9), bar 15 px =
    4.5 % of the height, 64 px = **51 %** of the width, centre at 49.4 % of
    the height; digits 78 px high = 23.6 % of the height. The first version
    had the bar at 58 % -- too wide."""
    W, H = o.w, o.h
    z = int(num(o.el.get('Numerator'), 1))
    nn = int(num(o.el.get('Denominator'), 2))
    whole = int(num(o.el.get('WholeNumber'), 0))
    # dimensions on the photo: stroke at 48 % of the height, digits ~23 % high (font
    # so ~0.33 H), content between 17 and 87 % -- the fraction sits CENTRED.
    fs = min(H * 0.33, W * 0.80)
    by = H * 0.494                    # fraction bar (photo: 49.4 % of the height)
    tw = max(2.0, H * 0.045)          # stroke width (photo: 4.5 % of the height)
    cx = W * (0.62 if whole else 0.5)
    # Half stroke width: photo 51 % of the box width, with a mixed number
    # (whole + fraction) a bit narrower so the whole number has room.
    br = W * (0.26 if whole else 0.255)
    p = [f'<rect x="0.5" y="0.5" width="{fmt(max(0.0, W - 1))}" '
         f'height="{fmt(max(0.0, H - 1))}" fill="#F7F7F7" stroke="#C9C9C9" '
         'stroke-width="1"/>',
         f'<g fill="#000000" font-family="Arial,Helvetica,sans-serif" '
         f'font-size="{fmt(fs)}" font-weight="bold" text-anchor="middle" '
         'style="user-select:none">',
         f'<text x="{fmt(cx)}" y="{fmt(by - fs * 0.18)}">{esc(str(z))}</text>',
         f'<text x="{fmt(cx)}" y="{fmt(by + fs * 0.95)}">{esc(str(nn))}</text>',
         '</g>',
         f'<line x1="{fmt(cx - br)}" y1="{fmt(by)}" x2="{fmt(cx + br)}" '
         f'y2="{fmt(by)}" stroke="#000000" stroke-width="{fmt(tw)}"/>']
    if whole:
        p.append(f'<text x="{fmt(W * 0.03)}" y="{fmt(by + fs * 0.95)}" '
                 f'fill="#000000" font-family="Arial,Helvetica,sans-serif" '
                 f'font-size="{fmt(fs * 1.5)}" font-weight="bold" '
                 f'style="user-select:none">{esc(str(whole))}</text>')
    return p


def _card(o, start):
    """Word cards: rectangle with a tab (BeginCard) or matching notch
    (EndCard), text large and HOLLOW (the white page shines through the
    letters, exactly as in the original)."""
    W, H = o.w, o.h
    txt = (o.el.get('Text') or '').strip()
    tw = W * 0.06                    # Nase
    th = H * 0.20
    ty = H * 0.10
    if start:
        d = (f'M0,0 H{fmt(W)} V{fmt(ty)} H{fmt(W + tw)} V{fmt(ty + th)} '
             f'H{fmt(W)} V{fmt(H)} H0 Z')
    else:
        d = (f'M0,{fmt(ty)} H{fmt(tw)} V{fmt(ty + th)} H0 V{fmt(H)} '
             f'H{fmt(W)} V0 H0 Z')
    p = [f'<path d="{d}" fill="none" stroke="#B4BECD" stroke-width="1.6"/>']
    if txt:
        p.append(f'<text x="{fmt(W / 2)}" y="{fmt(H * 0.56)}" '
                 'text-anchor="middle" dominant-baseline="middle" '
                 'font-family="Arial,Helvetica,sans-serif" '
                 f'font-size="{fmt(H * 0.62)}" fill="none" stroke="#8C97AB" '
                 f'stroke-width="1.6" textLength="{fmt(W * 0.86)}" '
                 f'lengthAdjust="spacingAndGlyphs" style="user-select:none">'
                 f'{esc(txt)}</text>')
    return p


def _card_start(o):
    return _card(o, True)


def _card_end(o):
    return _card(o, False)


def _set_square(o):
    """Set square: hypotenuse on top, tip at the bottom centre (45/45/90).

    Scale read off the screenshot, not guessed:
      * millimetres on the hypotenuse: 4.92 px per mm = **50 px/cm** (ruler).
      * the cm numbers run **from the CENTRE to both sides** (0 in the middle).
      * below the hypotenuse: parallel lines at 1 cm spacing, their numbers at
        both ends of the line.
      * between the lines hatch strokes growing towards the centre.
      * degree numbers in two rows on both legs: inside 10/20/30..., outside
        170/160/150...
      * all labels lie INSIDE the triangle, clipped to the triangle path."""
    W, H = o.w, o.h
    cx = W / 2.0
    C = GEODREIECK_CM
    cid = 'geoclip%d' % (abs(hash(o.el.get('Id') or 'x')) % 100000)
    o.zusatz += ' data-werkzeug="geodreieck"'
    koerper = f'M0,0 H{fmt(W)} L{fmt(cx)},{fmt(H)} Z'
    p = [f'<clipPath id="{cid}"><path d="{koerper}"/></clipPath>',
         f'<path d="{koerper}" fill="{ADDON_BODY}" fill-opacity="0.55" '
         f'stroke="{ADDON_STROKE}" stroke-width="1.6" stroke-linejoin="round"/>',
         f'<g clip-path="url(#{cid})">']
    # --- 1) hypotenuse: millimetre scale, cm numbers from the centre outwards
    lin, zif = [], []
    n_mm = int(cx / (C / 10.0))
    for k in range(-n_mm, n_mm + 1):
        x = cx + k * C / 10.0
        if x < 0.5 or x > W - 0.5:
            continue
        ist_cm = k % 10 == 0
        ln = 21 if ist_cm else (15 if k % 5 == 0 else 10)
        lin.append(f'<line x1="{fmt(x)}" y1="0" x2="{fmt(x)}" y2="{ln}"/>')
        if ist_cm:
            zif.append(f'<text x="{fmt(x)}" y="{ln + 11}">'
                       f'{abs(k) // 10}</text>')
    p.append('<g stroke="#3B4350" stroke-width="1.1" fill="none">'
             + ''.join(lin) + '</g>')
    p.append('<g fill="#2E3540" font-family="Arial,Helvetica,sans-serif" '
             'font-size="11" font-weight="bold" text-anchor="middle">'
             + ''.join(zif) + '</g>')
    # --- 2) parallel lines at 1 cm spacing, numbers at BOTH ends, hatch strokes
    gl, gz = [], []
    k = 1
    while k * C < H * 0.96 and k <= 4:
        y = k * C
        half = cx * (1 - y / H)
        x0, x1 = cx - half, cx + half
        gl.append(f'<line x1="{fmt(x0)}" y1="{fmt(y)}" '
                  f'x2="{fmt(x1)}" y2="{fmt(y)}"/>')
        gz.append(f'<text x="{fmt(x0 + 4)}" y="{fmt(y - 5)}">{k}</text>')
        gz.append(f'<text x="{fmt(x1 - 4)}" y="{fmt(y - 5)}">{k}</text>')
        # hatch strokes in the chamber ABOVE it (between row k-1 and k)
        y_ob, y_un = (k - 1) * C + 4, y - 4
        j = 0
        while True:
            x = cx - half - C * 0.12 + j * C * 1.5
            xa = max(x, cx - cx * (1 - y_un / H) + 10)
            xb = min(x + C * 0.5, cx + cx * (1 - y_ob / H) - 10)
            if xa > xb:
                j += 1
                if xa > cx + cx * (1 - y_un / H):
                    break
                continue
            page = 1 if xa < cx else -1
            gl.append(f'<line x1="{fmt(xa)}" y1="{fmt(y_un)}" '
                      f'x2="{fmt(xb)}" y2="{fmt(y_ob)}"/>'
                      if page > 0 else
                      f'<line x1="{fmt(xb)}" y1="{fmt(y_un)}" '
                      f'x2="{fmt(xa)}" y2="{fmt(y_ob)}"/>')
            j += 1
            if j > 24:
                break
        k += 1
    p.append('<g stroke="#98A2B2" stroke-width="0.8" fill="none">'
             + ''.join(gl) + '</g>')
    p.append('<g fill="#2E3540" font-family="Arial,Helvetica,sans-serif" '
             'font-size="11" font-weight="bold">' + ''.join(gz) + '</g>')
    # --- 3) centre line (carrier of cm 0 on the hypotenuse)
    p.append(f'<line x1="{fmt(cx)}" y1="0" x2="{fmt(cx)}" '
             f'y2="{fmt(min(H, 3.4 * C))}" stroke="#98A2B2" '
             'stroke-width="0.8"/>')
    # --- 4) degree numbers on both arms, two rows (inside 10/20/30 ...)
    def _grad(p0, p1):
        dx, dy = p1[0] - p0[0], p1[1] - p0[1]
        L = math.hypot(dx, dy) or 1.0
        ux, uy = dx / L, dy / L
        nx, ny = uy, -ux
        mx, my = (p0[0] + p1[0]) / 2.0, (p0[1] + p1[1]) / 2.0
        if (cx - mx) * nx + (H / 3.0 - my) * ny < 0:
            nx, ny = -nx, -ny
        ang = math.degrees(math.atan2(uy, ux))
        tk, nz = [], []
        for deg in range(0, 91):
            t = max(L * deg / 90.0, 16.0)
            bx, by = p0[0] + ux * t, p0[1] + uy * t
            ln = 9 if deg % 10 == 0 else (6 if deg % 5 == 0 else 4)
            tk.append(f'<line x1="{fmt(bx)}" y1="{fmt(by)}" '
                      f'x2="{fmt(bx + nx * ln)}" y2="{fmt(by + ny * ln)}"/>')
            if deg % 10 == 0:
                # inside the ascending row (10/20/30 …), outside 180-deg
                for row, val in ((17, deg), (31, 180 - deg)):
                    if deg == 90 and row == 31:
                        continue
                    tx, ty = bx + nx * row, by + ny * row
                    nz.append(f'<text x="{fmt(tx)}" y="{fmt(ty)}" '
                              'dominant-baseline="central" '
                              f'transform="rotate({ang:.2f},{fmt(tx)},{fmt(ty)})">'
                              f'{val}</text>')
        return tk, nz
    tk1, nz1 = _grad((0.0, 0.0), (cx, H))
    tk2, nz2 = _grad((W, 0.0), (cx, H))
    p.append('<g stroke="#3B4350" stroke-width="0.8" fill="none">'
             + ''.join(tk1) + ''.join(tk2) + '</g>')
    p.append('<g fill="#2E3540" font-family="Arial,Helvetica,sans-serif" '
             'font-size="9" text-anchor="middle" style="user-select:none">'
             + ''.join(nz1) + ''.join(nz2) + '</g>')
    p.append('</g>')          # Ende des Clips
    return p


def _protractor(o, full):
    """Protractor 180/360: body, two counter-running scales, rays every
    10 degrees, display bubble and the blue measuring needle (start position:
    to the left, display 0 degrees -- that is how it stands in the original)."""
    W, H = o.w, o.h
    o.zusatz += (' data-werkzeug="winkelmesser"' if not full
                 else ' data-werkzeug="winkelmesser360"')
    _cy = (o.h / 2.0) if full else (o.h * 0.965)
    o.zusatz += (f' data-mm-cx="{fmt(o.w / 2.0)}" data-mm-cy="{fmt(_cy)}"'
                 f' data-mm-voll="{1 if full else 0}" data-mm-w="0"')
    if full:
        R = min(W, H) / 2.0 - 1.0
        cx, cy = W / 2.0, H / 2.0
        spanne = 360
        koerper = (f'M{fmt(cx - R)},{fmt(cy)} A{fmt(R)},{fmt(R)} 0 1 1 '
                   f'{fmt(cx + R)},{fmt(cy)} A{fmt(R)},{fmt(R)} 0 1 1 '
                   f'{fmt(cx - R)},{fmt(cy)} Z')
    else:
        R = min(W / 2.0, H * 0.93)
        cx, cy = W / 2.0, H * 0.965
        spanne = 180
        koerper = (f'M{fmt(cx - R)},{fmt(cy)} A{fmt(R)},{fmt(R)} 0 0 1 '
                   f'{fmt(cx + R)},{fmt(cy)} Z')
    # The ANGLE WEDGE: between the 0 mark and the
    # measuring arm lies a coloured sector -- in the original the
    # area there is lighter/bluer than the rest of the body. It is drawn
    # first (below strokes, numbers and arm) and reset while dragging.
    o.zusatz += f' data-mm-r="{fmt(R)}"'
    p = [f'<path d="{koerper}" fill="{ADDON_BODY}" fill-opacity="0.55" '
         f'stroke="{ADDON_STROKE}" stroke-width="1.6"/>',
         '<path class="mm-keil" d="" fill="#6E9CD2" fill-opacity="0.30" '
         'stroke="none" pointer-events="none"/>']
    # direction of the scale -- read from the photo:
    # half circle 180: 0 LEFT, 90 top, 180 right
    # full circle 360: 0 LEFT, 90 top, 180 right, 270 bottom (photo 23.07.52:
    # "0" sits at 9 o'clock, "180" at 3, "270" at 6) -- so
    # the SAME position as on the half circle, just all round. The full circle
    # was rotated (0 on the right), so the wedge marked the wrong
    # part and the bubble showed the wrong value.
    def _pt(deg_, r):
        a = math.radians(deg_)
        return cx - r * math.cos(a), cy - r * math.sin(a)

    tk, nz, st = [], [], []
    for deg in range(0, spanne + 1):
        ln = 15 if deg % 10 == 0 else (10 if deg % 5 == 0 else 6)
        x1, y1 = _pt(deg, R)
        x2, y2 = _pt(deg, R - ln)
        tk.append(f'<line x1="{fmt(x1)}" y1="{fmt(y1)}" '
                  f'x2="{fmt(x2)}" y2="{fmt(y2)}"/>')
        if deg % 10 == 0 and deg < spanne:
            # Two rings: outside the main row, inside the counter row.
            # half circle: inside 180 - deg (0 left -> 180, 180 right -> 0)
            # full circle: inside (deg + 180) % 360 -- read from photo 23.07.52:
            # outside 0 / inside 180 (left), outside 90 / inside 270 (top),
            # outside 180 / inside 0 (right), outside 270 / inside 90 (bottom).
            # spacing 0.12 R, centred baseline -- otherwise the baseline pushes
            # the digits outwards by half the font.
            for row, val in ((R * 0.905, deg),
                             (R * 0.785, ((deg + 180) % 360) if full
                              else (180 - deg))):
                tx, ty = _pt(deg, row)
                rot = deg - 90
                nz.append(f'<text x="{fmt(tx)}" y="{fmt(ty)}" '
                          'dominant-baseline="central" '
                          f'transform="rotate({rot},{fmt(tx)},{fmt(ty)})">'
                          f'{val}</text>')
        if deg % 10 == 0:
            sx1, sy1 = _pt(deg, R * 0.10)
            sx2, sy2 = _pt(deg, R * 0.80)
            st.append(f'<line x1="{fmt(sx1)}" y1="{fmt(sy1)}" '
                      f'x2="{fmt(sx2)}" y2="{fmt(sy2)}"/>')
    p.append('<g stroke="#5A6472" stroke-width="0.6" fill="none">'
             + ''.join(st) + '</g>')
    p.append('<g stroke="#3B4350" stroke-width="0.9" fill="none">'
             + ''.join(tk) + '</g>')
    p.append('<g fill="#2E3540" font-family="Arial,Helvetica,sans-serif" '
             'font-size="%s" text-anchor="middle" style="user-select:none">'
             % fmt(max(7.0, R * 0.045)) + ''.join(nz) + '</g>')
    # Mittelloch
    p.append(f'<circle cx="{fmt(cx)}" cy="{fmt(cy)}" r="{fmt(R * 0.055)}" '
             'fill="#FFFFFF" stroke="#9AA4B2" stroke-width="0.9"/>')
    # display bubble (at the top in the original, or top centre)
    br = R * 0.12
    p.append(f'<circle cx="{fmt(cx)}" cy="{fmt(cy - R * 0.62)}" r="{fmt(br)}" '
             'fill="#FFFFFF" stroke="#C2C9D6" stroke-width="1.2"/>')
    p.append(f'<text data-mm-wert="1" x="{fmt(cx)}" y="{fmt(cy - R * 0.62)}" '
             'text-anchor="middle" dominant-baseline="middle" '
             'font-family="Arial,Helvetica,sans-serif" '
             f'font-size="{fmt(br * 0.72)}" font-weight="bold" fill="#2E3540">'
             '0&#176;</text>')
    # Measuring needle: draggable (it was fixed in the original).
    # start position to the left = 0 degrees; the JavaScript rotates the group about the
    # box centre and writes the degree value into the bubble.
    # start position in BOTH devices on the left (Easiteach preview: arm left,
    # bubble 0 degrees). On the full circle the arm tip therefore sits on the
    # 180 mark of the scale -- the bubble shows the ROTATION from the start, not
    # the scale value (arm at 150, bubble 331).
    ex, ey = _pt(0.0, R * 0.975)          # Startlage beider Geraete: LINKS = 0
    p.append('<g class="mm-arm" data-mm-arm="1" style="cursor:grab">')
    # HIT AREA: the visible needle is 3 px
    # thin -- on the board you only hit it to the millimetre, otherwise you pull
    # the whole device. Therefore below it lies a 14 px wide,
    # UNSICHTBARE Linie (Alpha 00 + pointer-events="stroke", Projektregel
    # "invisible != unclickable"). It rotates with the group and covers nothing.
    p.append(f'<line data-mm-hit="1" x1="{fmt(cx)}" y1="{fmt(cy)}" '
             f'x2="{fmt(ex)}" y2="{fmt(ey)}" stroke="#000000" '
             'stroke-opacity="0" stroke-width="14" pointer-events="stroke"/>')
    p.append(f'<line x1="{fmt(cx)}" y1="{fmt(cy)}" x2="{fmt(ex)}" '
             f'y2="{fmt(ey)}" stroke="#2E6BD6" stroke-width="3" '
             'pointer-events="none"/>')
    p.append(f'<circle cx="{fmt(ex)}" cy="{fmt(ey)}" r="{fmt(R * 0.045)}" '
             'fill="#2E6BD6"/>')
    p.append('</g>')
    return p


def _half_protractor(o):
    return _protractor(o, False)


def _full_protractor(o):
    return _protractor(o, True)


def _calliper(o):
    """Calliper: bar (grows with the object width) and two FIXED 54 px jaws that
    move outwards independently (LeftOffset / RightOffset). Reading = gap
    between the jaws, 1 px = 1 mm.

    For the browser each jaw is its own group `<g class="cp-backe" data-cp-backe="l|r">`
    with its base offset in `data-off`; the values sit on the object
    (`data-cp-lo/ro`). So JavaScript can drag a jaw and rewrite the reading in
    `<text class="cp-wert">` without rebuilding the drawing."""
    W, H = o.w, o.h
    lo = num(o.el.get('LeftOffset'), 0.0)
    ro = num(o.el.get('RightOffset'), 0.0)
    o.zusatz += (f' data-werkzeug="schieblehre" data-cp-lo="{lo:.4f}"'
                 f' data-cp-ro="{ro:.4f}" data-cp-f="1" data-cp-einheit="mm"')
    beam = H * 0.33
    gid = 'cp%d' % (abs(hash((W, H))) % 99999)
    p = [f'<defs><linearGradient id="{gid}" x1="0" y1="0" x2="0" y2="1">'
         '<stop offset="0" stop-color="#E6EBF3"/>'
         '<stop offset="0.45" stop-color="#C6D0DE"/>'
         '<stop offset="1" stop-color="#AEBACB"/></linearGradient></defs>']
    # Balken
    p.append(f'<rect class="cp-balken" x="0" y="0" width="{fmt(W)}" '
             f'height="{fmt(beam)}" rx="{fmt(beam * 0.42)}" fill="url(#{gid})" '
             'stroke="#8B96A6" stroke-width="1.2"/>')
    # value box (click changes value and unit)
    bx, bw = W * 0.22, W * 0.56
    bh, by = beam * 0.60, beam * 0.20
    p.append('<g class="cp-kasten">')
    p.append(f'<rect x="{fmt(bx)}" y="{fmt(by)}" width="{fmt(bw)}" '
             f'height="{fmt(bh)}" rx="{fmt(bh * 0.22)}" fill="#FBFCFE" '
             'stroke="#A9B4C2" stroke-width="1.1"/>')
    value = ro - lo - CALLIPER_NULL
    p.append(f'<text class="cp-wert" x="{fmt(W / 2)}" y="{fmt(by + bh * 0.62)}" '
             'text-anchor="middle" dominant-baseline="middle" '
             'font-family="Arial,Helvetica,sans-serif" '
             f'font-size="{fmt(beam * 0.34)}" font-weight="bold" fill="#111111" '
             'style="user-select:none;cursor:pointer">'
             f'{esc(addon_mm(value))} mm</text>')
    p.append('</g>')
    # width grip: own handle, only pulls the bar width
    grx, gry, grr = W - beam * 0.30, beam / 2, beam * 0.34
    p.append('<g class="cpgrip">')
    p.append(f'<circle cx="{fmt(grx)}" cy="{fmt(gry)}" r="{fmt(grr)}" '
             'fill="#FFFFFF" stroke="#1F7AC0" stroke-width="2" '
             'data-griff="cplaenge" style="cursor:ew-resize"/>')
    p.append(f'<path d="M{fmt(grx - grr * 0.5)},{fmt(gry)} '
             f'L{fmt(grx + grr * 0.5)},{fmt(gry)} '
             f'M{fmt(grx - grr * 0.5)},{fmt(gry)} l{fmt(grr * 0.28)},'
             f'{fmt(-grr * 0.28)} M{fmt(grx - grr * 0.5)},{fmt(gry)} '
             f'l{fmt(grr * 0.28)},{fmt(grr * 0.28)} '
             f'M{fmt(grx + grr * 0.5)},{fmt(gry)} l{fmt(-grr * 0.28)},'
             f'{fmt(-grr * 0.28)} M{fmt(grx + grr * 0.5)},{fmt(gry)} '
             f'l{fmt(-grr * 0.28)},{fmt(grr * 0.28)}" '
             'stroke="#1F7AC0" stroke-width="1.6" fill="none" '
             'pointer-events="none"/>')
    p.append('</g>')
    # jaws: outer edge at offset + 46, fixed width, outer edge slanted
    for page, x_outer, nr in (('l', CALLIPER_EDGE + lo, True),
                                ('r', CALLIPER_EDGE + ro, False)):
        s = 1.0 if nr else -1.0
        xi = x_outer + s * CALLIPER_JAW
        xb = x_outer + s * CALLIPER_JAW * 0.80      # foot (measured 11 of 54)
        d = (f'M{fmt(x_outer)},{fmt(beam)} L{fmt(xi)},{fmt(beam)} '
             f'L{fmt(xi)},{fmt(H)} L{fmt(xb)},{fmt(H)} Z')
        kn = CALLIPER_JAW * 0.42
        kx = x_outer + (CALLIPER_JAW / 2.0) * s
        ky = beam + (H - beam) * 0.30
        p.append(f'<g class="cp-backe" data-cp-backe="{page}" '
                 f'data-off="{fmt(x_outer)}" style="cursor:ew-resize">')
        p.append(f'<path d="{d}" fill="url(#{gid})" '
                 'stroke="#8B96A6" stroke-width="1.2" pointer-events="all"/>')
        p.append(f'<circle cx="{fmt(kx)}" cy="{fmt(ky)}" r="{fmt(kn)}" '
                 'fill="#3E4859" stroke="#8B96A6" stroke-width="1"/>')
        p.append(f'<path d="M{fmt(kx - kn * 0.55)},{fmt(ky)} '
                 f'L{fmt(kx + kn * 0.55)},{fmt(ky)} M{fmt(kx - kn * 0.55)},'
                 f'{fmt(ky)} l{fmt(kn * 0.3)},{fmt(-kn * 0.3)} '
                 f'M{fmt(kx - kn * 0.55)},{fmt(ky)} l{fmt(kn * 0.3)},'
                 f'{fmt(kn * 0.3)} M{fmt(kx + kn * 0.55)},{fmt(ky)} '
                 f'l{fmt(-kn * 0.3)},{fmt(-kn * 0.3)} '
                 f'M{fmt(kx + kn * 0.55)},{fmt(ky)} l{fmt(-kn * 0.3)},'
                 f'{fmt(kn * 0.3)}" stroke="#D9DFEC" stroke-width="1.3" '
                 'fill="none"/>')
        p.append('</g>')
    return p


def _compass(o):
    """Compass = pen body. The needle sits in the box centre (there the object
    rotates), the pen at the left box edge: radius = W/2. The drawn arc stands
    in the file as its own <Drawing> and comes along by itself.

    Operation (the three strokes in presentation mode, without having to
    choose the pen first):

      A  drag the tip     -> the compass swings about the needle and draws an
                             arc into the ink level
      B  drag the body    -> move (done by the normal object drag)
      C  drag the needle  -> change the radius; the needle stays

    For that the drawing is its own group (`zk-zeichnung`): when dragging the
    radius it is stretched in x (x scaling), not rebuilt."""
    W, H = o.w, o.h
    cx, cy = W / 2.0, H / 2.0
    L = cx                                   # Arm laenge = halbe Kastenbreite
    bh = H * 0.46                            # Koerperhoehe
    body = '#C3CDDC'
    o.zusatz += (' data-werkzeug="zirkel"'
                 f' data-zk-w0="{fmt(W)}" data-zk-h0="{fmt(H)}"'
                 f' data-zk-l="{fmt(L)}"')
    p = ['<g class="zk-zeichnung">']
    # --- pen body (long cap) from the tip to the needle
    p.append(f'<path d="M{fmt(L * 0.19)},{fmt(cy - bh / 2)} '
             f'L{fmt(L * 0.90)},{fmt(cy - bh * 0.34)} '
             f'L{fmt(L * 0.985)},{fmt(cy)} '
             f'L{fmt(L * 0.90)},{fmt(cy + bh * 0.34)} '
             f'L{fmt(L * 0.19)},{fmt(cy + bh / 2)} Z" '
             f'fill="{body}" stroke="#8B96A6" stroke-width="1.2" '
             'stroke-linejoin="round"/>')
    # --- nib (tip): yellow-green cone, behind it the red cap
    # (that is what the original piece looks like) + grip area A
    p.append('<g class="zk-spitze" data-zk-tip="1" style="cursor:crosshair">')
    p.append(f'<circle cx="{fmt(L * 0.10)}" cy="{fmt(cy)}" '
             f'r="{fmt(bh * 0.62)}" fill="#FFFFFF" fill-opacity="0.001" '
             'pointer-events="all"/>')
    p.append(f'<path d="M{fmt(L * 0.02)},{fmt(cy)} L{fmt(L * 0.135)},'
             f'{fmt(cy - bh * 0.44)} L{fmt(L * 0.135)},{fmt(cy + bh * 0.44)} Z" '
             'fill="#D9C348" stroke="#8B96A6" stroke-width="0.8"/>')
    p.append(f'<path d="M{fmt(L * 0.055)},{fmt(cy - bh * 0.19)} '
             f'L{fmt(L * 0.135)},{fmt(cy - bh * 0.44)} '
             f'L{fmt(L * 0.135)},{fmt(cy + bh * 0.44)} '
             f'L{fmt(L * 0.055)},{fmt(cy + bh * 0.19)} Z" fill="#6EA936"/>')
    p.append(f'<ellipse cx="{fmt(L * 0.165)}" cy="{fmt(cy)}" '
             f'rx="{fmt(L * 0.035)}" ry="{fmt(bh * 0.44)}" fill="#C0705F" '
             'stroke="#8B96A6" stroke-width="0.8"/>')
    p.append('</g>')
    # --- clip with a white dot
    p.append(f'<rect x="{fmt(L * 0.44)}" y="{fmt(cy - bh * 0.62)}" '
             f'width="{fmt(L * 0.13)}" height="{fmt(bh * 1.24)}" rx="2" '
             'fill="#33404F"/>')
    p.append(f'<circle cx="{fmt(L * 0.505)}" cy="{fmt(cy)}" '
             f'r="{fmt(bh * 0.20)}" fill="#E9EDF3"/>')
    # --- needle (pivot) + grip area C
    p.append('<g class="zk-nadel" data-zk-needle="1" style="cursor:ew-resize">')
    p.append(f'<circle cx="{fmt(L)}" cy="{fmt(cy)}" r="{fmt(bh * 0.62)}" '
             'fill="#FFFFFF" fill-opacity="0.001" pointer-events="all"/>')
    p.append(f'<path d="M{fmt(L * 0.985)},{fmt(cy - bh * 0.12)} '
             f'L{fmt(L * 1.02)},{fmt(cy)} L{fmt(L * 0.985)},{fmt(cy + bh * 0.12)} Z" '
             'fill="#3E4859"/>')
    p.append('</g>')
    p.append('</g>')                     # Ende zk-zeichnung
    return p


# ------------------------------------------- Chart maker (Charts.swf)
# Flex "Chart maker". State: `<data><chart version="1" title=...
# firstColumnTitle=... secondColumnTitle=... options="0|1|2"
# showGrid="true|false"><rows><row id label value text/> ... 12 rows`.
# options = chart type (0 bars, 1 line, 2 pie), showGrid = "Show table".
# Table, chart and footer are HTML in the <foreignObject>; chInit() draws
# them in the browser (data keys type/table/title/col1/col2/rows).
CH_TYPE = {'0': 'bar', '1': 'line', '2': 'pie'}
CH_ROWS = 12                          # the table always has twelve rows


def _charts(o, ch):
    """Chart maker: data table + chart, see chInit()."""
    kind = CH_TYPE.get((ch.get('options') or '0').strip(), 'bar')
    table = (ch.get('showGrid') or 'true').strip().lower() == 'true'
    rows = []
    for r in ch.findall('rows/row'):
        rows.append([(r.get('label') or '').strip(),
                     (r.get('value') or '').strip()])
    while len(rows) < CH_ROWS:
        rows.append(['', ''])
    rows = rows[:CH_ROWS]
    data = {'type': kind, 'table': table,
            'title': (ch.get('title') or '').strip(),
            'col1': (ch.get('firstColumnTitle') or '').strip(),
            'col2': (ch.get('secondColumnTitle') or '').strip(),
            'rows': rows}
    o.report['charts'] = o.report.get('charts', 0) + 1
    uid = (o.el.get('Id') or 'ch').replace('-', '')[:10]
    return [
        f'<g class="ch" data-ch="1" data-ch-w="{fmt(o.w)}" '
        f'data-ch-h="{fmt(o.h)}" data-ch-uid="{uid}" '
        f'data-ch-data="{_zf_attr(json.dumps(data, ensure_ascii=False))}">',
        f'<foreignObject class="ch-fo" x="0" y="0" width="{fmt(o.w)}" '
        f'height="{fmt(o.h)}">',
        '<div xmlns="http://www.w3.org/1999/xhtml" class="ch-win" '
        'data-fixed="1" data-ch-win=""></div></foreignObject></g>']


# ------------------------------------------- Calculator (Calculator.swf)
# No state: `<State/>` is empty and the keypad lives only in the SWF, so the
# resource name behind `<Source>` decides which calculator it is. Function set
# from the reference file, arithmetic as a school calculator (see kaPress).
# The keypad is HTML in the <foreignObject>, as in the chart maker.
KA_KINDS = {'calculator.swf': 'simple',
            'scientificcalculator.swf': 'scientific'}
KA_BUILT = ('simple', 'scientific')
KA_W, KA_H = 237.0, 352.0               # widget box in the reference file


def _ka_kind(o):
    """Which calculator a <Widget> is -- from its resource name.

    A state is not available (empty <State/>), so the SWF name is the only
    clue: resources/<guid>/Calculator.swf vs. ScientificCalculator.swf."""
    guid = (o.el.findtext('Source') or '').strip()
    if not guid:
        return None
    pre = 'resources/' + guid.replace('\\', '/') + '/'
    for n in o.assets.names:
        rest = n[len(pre):] if n.startswith(pre) else ''
        if rest and '/' not in rest and rest.lower().endswith('.swf'):
            kind = KA_KINDS.get(rest.lower())
            if kind:
                return kind
    return None


def _calculator(o, kind):
    """Calculator: empty window in the SVG, keypad and arithmetic in kaInit."""
    o.report['calculator'] = o.report.get('calculator', 0) + 1
    uid = (o.el.get('Id') or 'ka').replace('-', '')[:10]
    return [
        f'<g class="ka" data-ka="1" data-ka-kind="{kind}" '
        f'data-ka-w="{fmt(o.w)}" data-ka-h="{fmt(o.h)}" '
        f'data-ka-uid="{uid}">',
        f'<foreignObject class="ka-fo" x="0" y="0" width="{fmt(o.w)}" '
        f'height="{fmt(o.h)}">',
        '<div xmlns="http://www.w3.org/1999/xhtml" class="ka-win" '
        'data-fixed="1" data-ka-win=""></div></foreignObject></g>']


# ------------------------------------------- PictureReveal (Flash-Puzzle)
# Easiteach embeds this widget in many files: a cover of
# tiles over the page image that drops away tile by tile on click (below
# the image section appears; without an image below it the white
# page). EVERYTHING is read generically from the STATE of the widget
# (base64 XML in the widget element) -- the same rule for every future
# PictureReveal file:
#
# grid from the extremes of the edge coordinates: x = row, y = column
# (proven among others by removePiece in one sample row 1/2
# AND names column 4/5 -- column 5 only exists with 11 columns)
# tile shape male/female per seam; without an entry the seam is STRAIGHT
# (reference: screenshot of the original)
# level difficulty -> fixed tile size per level
# (measured: level 1 large, 2 medium, 3 small)
# squares without edges in the state: grid from the level tile size,
# straight edges instead of tabs (same size as the puzzle)
# removePiece removes -> tile starts away (page image visible)
#
# The puzzle area is the widget box MINUS the bar strip -- the pieces
# never grow into the bar. Whether the strip
# whether the faithful GUI is shown is decided by --widget-bar (default off).
PZ_BAR = 44.0                                # Leistenstreifen (Original-GUI)
PZ_GROESSE = {1: 52.0, 2: 46.0, 3: 40.0}     # target tile per level (measured)
PZ_LABEL = 'Wählen Sie den Schwierigkeitsgrad: wähle eine Figur:'


def _pz_edge(r, c, waag, seed):
    """Edge value of the seam (r, c): identical for both neighbours."""
    v = (r * 73856093 ^ c * 19349663 ^ (83492791 if waag else 0) ^ seed) & 0xffffffff
    return ((v >> 7) & 1) == 1


def _pz_path(x, y, tw, th, dirn):
    """Outline of ONE tile. dirn = [top, right, bottom, left] with
    0 = straight, +1 = tab out, -1 = notch (mirror of the neighbour -> the
    tiles fit exactly)."""
    edges = [((x, y), (1.0, 0.0), tw, (0.0, -1.0)),
              ((x + tw, y), (0.0, 1.0), th, (1.0, 0.0)),
              ((x + tw, y + th), (-1.0, 0.0), tw, (0.0, 1.0)),
              ((x, y + th), (0.0, -1.0), th, (-1.0, 0.0))]
    d = [f'M{fmt(x)},{fmt(y)}']
    for (p0, dirv, ln, nrm), dr in zip(edges, dirn):
        def pt(t, off, p0=p0, dirv=dirv, ln=ln, nrm=nrm):
            return (p0[0] + dirv[0] * t * ln + nrm[0] * off,
                    p0[1] + dirv[1] * t * ln + nrm[1] * off)
        if not dr:
            e = pt(1.0, 0.0)
            d.append(f'L{fmt(e[0])},{fmt(e[1])}')
            continue
        s = 0.34 * dr * ln                      # tab ~1/3 of the edge length
        a, c1, c2, b, e = (pt(0.33, 0.0), pt(0.38, s), pt(0.62, s),
                           pt(0.67, 0.0), pt(1.0, 0.0))
        d.append(f'L{fmt(a[0])},{fmt(a[1])}C{fmt(c1[0])},{fmt(c1[1])} '
                 f'{fmt(c2[0])},{fmt(c2[1])} {fmt(b[0])},{fmt(b[1])}'
                 f'L{fmt(e[0])},{fmt(e[1])}')
    d.append('Z')
    return ''.join(d)


def _picture_reveal(o):
    """PictureReveal: tile cover over the page image (see PZ_* above)."""
    # The calculators carry NO state -- the SWF name decides (see _ka_kind).
    kind = _ka_kind(o)
    if kind in KA_BUILT:
        return _calculator(o, kind)
    st = o.el.find('State')
    sroot = None
    if st is not None and (st.text or '').strip():
        try:
            sroot = ET.fromstring(
                base64.b64decode(st.text.strip()).decode('utf-8', 'replace'))
        except Exception:
            sroot = None
    # Stopwatch (`TimerWidget.swf`, one sample page 3): own state
    # `<data><timerWidget.../></data>` -- layout and operation see
    # _stoppuhr. Check before PictureReveal, otherwise the stopwatch lands
    # in the catch-all "unknown Flash widget".
    tw = sroot.find('timerWidget') if sroot is not None else None
    if tw is not None:
        return _stopwatch(o, tw)
    # Clock (`Clock.swf`, one sample page 4): own state `<data><clock.../>`
    # -- layout and operation see _uhr. Also BEFORE PictureReveal
    # check, otherwise it lands in the catch-all "unknown Flash widget".
    cl = sroot.find('clock') if sroot is not None else None
    if cl is not None:
        return _clock(o, cl)
    # Teaching clock (`JudyClock.swf`, one sample page 5): own state
    # `<judyclock version="1.0">` -- layout and operation see _lehruhr.
    # ATTENTION: for the teaching clock `<judyclock>` is the ROOT ELEMENT of the
    # of the state (no `<data>` wrapper as for clock and stopwatch) -- `find`
    # does not find the root element, hence `iter`.
    jc = next(iter(sroot.iter('judyclock')), None) if sroot is not None else None
    if jc is not None:
        return _lehruhr(o, jc)
    # dice cup (`Dice.swf`, one sample page 8): own state
    # `<data><dice.../></data>` -- layout and operation see _wuerfel.
    # Also check BEFORE PictureReveal, otherwise it lands in the
    # Sammelposten "unbekanntes Flash-Widget".
    di = sroot.find('dice') if sroot is not None else None
    if di is not None:
        return _dice(o, di)
    # Zufallsgenerator (`Literacy.swf` one sample S.10 / `Mathematics.swf` S.11):
    # own state `<data><randomItem version="1.1">` -- structure, operation
    # and evidence see _zufall. Also check BEFORE PictureReveal,
    # otherwise it lands in the catch-all "unknown Flash widget".
    rnd = sroot.find('randomItem') if sroot is not None else None
    if rnd is not None:
        return _random(o, rnd)
    # Matching pairs (`MatchingPairs.swf`): own state
    # `<data><matching_pair ...>` -- layout and operation see _matching_pairs.
    mpr = sroot.find('matching_pair') if sroot is not None else None
    if mpr is not None:
        return _matching_pairs(o, mpr)
    # Chart maker (`Charts.swf`): own state `<data><chart version="1" ...>`
    # -- layout and behaviour: see _charts.
    ch = sroot.find('chart') if sroot is not None else None
    if ch is not None:
        return _charts(o, ch)
    pr = sroot.find('pictureReveal') if sroot is not None else None
    if pr is None:
        o.report['unsupported'].add('Widget')   # anderes Flash-Widget
        return []
    level = {'easy': 1, 'medium': 2}.get(
        (pr.get('difficulty') or 'medium').lower(), 3)
    square = (pr.get('shapeType') or 'puzzlePieces') == 'squares'
    spielt = (pr.get('playing') or 'false').lower() == 'true'
    entfernt = {(int(num(rp.get('row'))), int(num(rp.get('col'))))
                for rp in pr.findall('removePiece')}
    # --- grid: extremes of the edge coordinates; without edges
    # (squares widget) the tile is computed from the level size.
    xs, ys = [], []
    for dat in (sroot.findall('puzzle_data/data') if sroot is not None else []):
        m = re.match(r'(\d+),(\d+)', dat.get('coordinates') or '')
        if m:
            xs.append(int(m.group(1)))
            ys.append(int(m.group(2)))
    barh = PZ_BAR if o.h >= 90 else max(16.0, o.h * 0.25)
    area_h = o.h - barh
    if xs:
        rows, columns = max(xs) + 1, max(ys) + 1
        grid = 'state'
    else:
        s = PZ_GROESSE[level]
        columns = max(1, round(o.w / s))
        rows = max(1, round(area_h / s))
        grid = 'level'
        entfernt = set()                        # indices on the new grid are wrong
    seed = 0
    for ch in (o.el.get('Id') or 'pictureReveal'):
        seed = (seed * 131 + ord(ch)) & 0xffffffff
    tw, th = o.w / columns, area_h / rows
    fill = '#5a5ad8' if spielt else '#ffffff'
    kontur = '#9c9cf0' if spielt else '#2f2f2f'
    kacheln = []
    for r in range(rows):
        for c in range(columns):
            dirn = [0, 0, 0, 0]
            if not square:
                if r > 0:                        # seam above this tile
                    dirn[0] = -1 if _pz_edge(r, c, True, seed) else 1
                if r < rows - 1:               # seam below this tile
                    dirn[2] = 1 if _pz_edge(r + 1, c, True, seed) else -1
                if c > 0:                        # Naht links
                    dirn[3] = -1 if _pz_edge(r, c, False, seed) else 1
                if c < columns - 1:              # Naht rechts
                    dirn[1] = 1 if _pz_edge(r, c + 1, False, seed) else -1
            weg = (r, c) in entfernt
            # Revealed = fill/stroke gone, but the AREA stays clickable
            # (pointer-events) -- only this way a piece can be
            # covered again, as in Easiteach (click on the empty spot).
            attr = (f'<path class="pz-t" data-r="{r}" data-c="{c}"'
                    + (' data-off="1" data-rm="1"' if weg else ''))
            attr += (f' d="{_pz_path(c * tw, r * th, tw, th, dirn)}"'
                     f' fill="{"none" if weg else fill}"'
                     f' stroke="{"none" if weg else kontur}" stroke-width="1.4"'
                     + (' pointer-events="all"' if weg else '') + '/>')
            kacheln.append(attr)
    wegs = (';'.join(f'{r}:{c}' for r, c in sorted(entfernt))
            if grid == 'state' and entfernt else '')
    form = 'quadrat' if square else 'puzzle'
    o.report['puzzles'] = o.report.get('puzzles', 0) + 1
    out = [f'<g class="pz" data-pz="{seed}" data-pzw="{fmt(o.w)}" '
           f'data-pzh="{fmt(area_h)}" data-level="{level}" '
           f'data-shape="{form}" data-cover="{fill}" data-lcol="{kontur}" '
           f'data-grid="{grid}" data-rows="{rows}" data-cols="{columns}"'
           + (f' data-weg="{wegs}"' if wegs else '') + '>']
    out += kacheln
    out.append('</g>')
    if o.report.get('widget_bar'):
        sel = {1: '', 2: '', 3: ''}
        sel[level] = ' selected'
        if square:
            form_opt = ('<option>Puzzle Teile</option>'
                        '<option selected>Quadrate</option>')
        else:
            form_opt = ('<option selected>Puzzle Teile</option>'
                        '<option>Quadrate</option>')
        out.append(
            f'<foreignObject x="0" y="{fmt(area_h)}" '
            f'width="{fmt(o.w)}" height="{fmt(barh)}">'
            '<div class="pz-bar" xmlns="http://www.w3.org/1999/xhtml">'
            f'<div class="pz-label">{PZ_LABEL}</div><div class="pz-row">'
            '<select data-pzlevel aria-label="Schwierigkeitsgrad">'
            f'<option{sel[1]}>Level 1</option><option{sel[2]}>Level 2</option>'
            f'<option{sel[3]}>Level 3</option></select>'
            f'<select data-pzshape aria-label="Form">{form_opt}</select>'
            '<button data-pzcmd="hide">Verdecken</button>'
            '<button data-pzcmd="all" class="acc">Alle zeigen</button>'
            '<button data-pzcmd="play" class="acc" title="Auf Spielen klicken, '
            'so that the image is revealed step by step">▶</button>'
            '</div></div></foreignObject>')
    return out


# ================================================= Stoppuhr (Flash-Nachbau)
#
# one sample page 3, source `TimerWidget.swf` (Easiteach Next Generation 2013).
# The widget is ONE device with two faces (analog/digital) and two
# Laufrichtungen:
#
# Counting up classic stopwatch: 0 -> upwards. If "stopwatch
# stoppen um" angehakt (`alarmEnabled` + `alarmMins/Secs`),
# it stops at the set value.
# Counting down remaining time runs downwards; the second hand turns
# BACKWARDS, at 0 it stops.
#
# In both cases: tone + message window with its own text
# (`alarmText`), the window stays until "close",
# the tone keeps running until then. Reset restores the set value
# when counting down, and 0 when counting up.
#
# operation: centred top button = start/stop, the diagonal
# next to it on the right = reset, gear on the case = "time settings".
#
# MEASURED on the captures (1262x988 px == widget box 465x357):
# case centre (427, 579) px, case r 388, dial r 315,
# chrome ring 315..336, second numbers r 220..270 (height 50),
# Minutenblatt: gepunkteter Kreis r 60, Zahlen r 52,
# roter Zeiger bis r 293 (Breite 8), Nabe r 14,
# digitales LCD-Feld x 203..660 / y 447..671.
# Converted at 2.74 px per unit, everything is in the SU_* numbers below.
#
# tones: the four sounds are NOT in the .swf (no DefineSound) and
# not in the .etng either -- they come from the Easiteach installation, which
# is not reachable here. Therefore all four are synthesised in-house
# (SU_TONARTEN, `_su_wav`): no foreign material, no licence question.
SU_W, SU_H = 465.0, 357.0          # Bezugskasten (Widget-Groesse in one sample)
SU_CX, SU_CY = 156.0, 211.0        # Gehaeusemitte
SU_R_CASE = 142.0                  # oranges Gehaeuse aussen
SU_R_BEZEL = 123.0                 # Chromring aussen
SU_R_DIAL = 115.0                  # Zifferblatt
SU_R_TAST = 111.0                  # Teilstrich-Aussenkante
SU_R_NUMBER = 89.0                   # centre of the second numbers
SU_MIN_CY = 199.0                  # Mitte des Minutenblatts
SU_MIN_R_RING = 48.0               # gepunkteter Minutenkreis
SU_MIN_R_NUMBER = 36.0               # Minuten-Zahlen
SU_SEK_LEN, SU_SEK_W = 107.0, 3.2  # roter Zeiger
SU_MIN_LEN, SU_MIN_W = 38.0, 2.6   # schwarzer Minutenzeiger
SU_HUB = 5.2
SU_KRONE = dict(x=117.0, y=13.0, w=78.0, h=28.0,  # Knopf oben mittig
                nx=138.0, ny=40.0, nw=36.0, nh=32.0)
SU_RESET = dict(cx=238.0, cy=62.0, w=34.0, h=64.0, dreh=33.0)
SU_ZAHNRAD = dict(cx=277.0, cy=130.0, r=20.0)
SU_LCD = dict(x=74.0, y=163.0, w=167.0, h=82.0)
# alarm tones: keys as in the XML (`alarmChime`), order as in the menu
# (photo "settings menu 2": none, tone, horn,
# broken glass, siren).
SU_TONARTEN = ('none', 'tone', 'horn', 'glass', 'siren')
SU_CHIME = {'sound_1': 'tone', 'sound_2': 'horn',
            'sound_3': 'glass', 'sound_4': 'siren'}
_SU_TONE_CACHE = {}


def _su_wav(kind):
    """Synthesise an alarm tone (11025 Hz, 8 bit, mono, 0.9 s).

    All four sounds are computed here -- no foreign material. The loop level
    goes to zero at both ends so the repetition (the alarm runs until "close")
    does not click."""
    import math
    sr = 11025
    duration = 0.9
    n = int(sr * duration)
    rnd = 7331
    raw = []
    phase = 0.0
    vor = 0.0
    for i in range(n):
        t = i / sr
        rnd = (rnd * 1103515245 + 12345) & 0x7FFFFFFF
        weiss = (rnd / 0x7FFFFFFF) * 2.0 - 1.0
        if kind == 'tone':
            # zwei kurze Piepse (1 kHz), dazwischen Pause
            s = 0.0
            for a in (0.02, 0.24):
                if a <= t < a + 0.11:
                    h = min(1.0, (t - a) / 0.006, (a + 0.11 - t) / 0.008)
                    s = 0.55 * h * math.sin(2 * math.pi * 1000.0 * t)
        elif kind == 'horn':
            # car horn: two sawtooths a fifth apart, sustained
            if t < 0.5:
                h = min(1.0, t / 0.02, (0.5 - t) / 0.05)
                s = h * 0.30 * ((2 * ((415 * t) % 1.0) - 1)
                                + (2 * ((523 * t) % 1.0) - 1))
            else:
                s = 0.0
        elif kind == 'glass':
            # zerbrochenes Glas: Rauschsalve + drei Splitter-Pings
            s = 0.0
            if t < 0.55:
                s += 0.42 * math.exp(-9.0 * t) * (weiss - vor) * 1.6
                vor = weiss
            for a, f in ((0.015, 2600.0), (0.115, 3100.0), (0.255, 2200.0)):
                if t >= a:
                    s += 0.30 * math.exp(-28.0 * (t - a)) * math.sin(
                        2 * math.pi * f * (t - a))
        else:                                   # 'siren'
            f = 760.0 + 380.0 * math.sin(2 * math.pi * t / 0.9)
            phase += 2 * math.pi * f / sr
            h = min(1.0, t / 0.05, (duration - t) / 0.05)
            s = h * 0.45 * math.sin(phase)
        raw.append(max(-1.0, min(1.0, s)))
    daten = bytes(int(128 + 110 * v) for v in raw)
    kopf = (b'RIFF' + (36 + len(daten)).to_bytes(4, 'little') + b'WAVEfmt '
            + (16).to_bytes(4, 'little') + (1).to_bytes(2, 'little')
            + (1).to_bytes(2, 'little') + sr.to_bytes(4, 'little')
            + (sr).to_bytes(4, 'little') + (1).to_bytes(2, 'little')
            + (8).to_bytes(2, 'little') + b'data'
            + len(daten).to_bytes(4, 'little'))
    return kopf + daten


def _su_tone_b64(kind):
    """data: URI content of an alarm tone (cached, 4 sounds per document)."""
    if kind not in _SU_TONE_CACHE:
        import base64
        _SU_TONE_CACHE[kind] = base64.b64encode(_su_wav(kind)).decode('ascii')
    return _SU_TONE_CACHE[kind]


def _su_number(n):
    """Number without superfluous zeros (SVG coordinates)."""
    return ('%.2f' % n).rstrip('0').rstrip('.')


def _su_digits(x, y, w, h):
    """Seven-segment digit as a path list -- one <g class="su-ziff">.

    Segments as lines with round caps: that comes closer to the LCD font of
    the template than boxes and still stays small in the source."""
    bx, by, bw, bh = x, y, w, h
    center = bh / 2.0
    seg = {'a': (bx + 2, by + 2, bx + bw - 2, by + 2),
           'f': (bx + 1, by + 4, bx + 1, by + center - 1),
           'b': (bx + bw - 1, by + 4, bx + bw - 1, by + center - 1),
           'g': (bx + 2, by + center, bx + bw - 2, by + center),
           'e': (bx + 1, by + center + 1, bx + 1, by + bh - 4),
           'c': (bx + bw - 1, by + center + 1, bx + bw - 1, by + bh - 4),
           'd': (bx + 2, by + bh - 2, bx + bw - 2, by + bh - 2)}
    st = max(3.0, min(w, h) * 0.22)
    p = [f'<g class="su-ziff" fill="none" stroke="#26263a" '
         f'stroke-width="{_su_number(st)}" stroke-linecap="round">']
    for k in 'abcdefg':
        x1, y1, x2, y2 = seg[k]
        p.append(f'<line class="su-seg" data-seg="{k}" '
                 f'x1="{_su_number(x1)}" y1="{_su_number(y1)}" '
                 f'x2="{_su_number(x2)}" y2="{_su_number(y2)}"/>')
    p.append('</g>')
    return ''.join(p)


def _su_face_analog(uid, visible='analog'):
    """Zifferblatt: Teilstriche, Sekundenzahlen, Minutenblatt."""
    st = '' if visible == 'analog' else ' style="display:none"'
    out = [f'<g class="su-analog"{st}>']
    # --- tick ring: 60 ticks, every 5th longer and darker
    for i in range(60):
        w = i * 6.0
        large = (i % 5 == 0)
        r1 = SU_R_TAST - (9.0 if large else 6.0)
        r2 = SU_R_TAST
        width = 2.1 if large else 0.9
        color = '#3A3A3A' if large else '#8C8C8C'
        out.append(
            f'<line transform="rotate({_su_number(w)} {_su_number(SU_CX)} '
            f'{_su_number(SU_CY)})" x1="{_su_number(SU_CX)}" '
            f'y1="{_su_number(SU_CY - r2)}" x2="{_su_number(SU_CX)}" '
            f'y2="{_su_number(SU_CY - r1)}" stroke="{color}" '
            f'stroke-width="{_su_number(width)}" stroke-linecap="butt"/>')
    # --- second numbers 5..60 (60 at the top, clockwise).
    # The digits stand UPRIGHT (in the original they are not rotated along),
    # so they sit on the circle and are not rotated with it.
    for i in range(12):
        value = (i + 1) * 5
        text = '60' if value == 60 else str(value)
        a = math.radians(value * 6.0)
        px = SU_CX + SU_R_NUMBER * math.sin(a)
        py = SU_CY - SU_R_NUMBER * math.cos(a)
        out.append(
            f'<text class="su-zahl" x="{_su_number(px)}" y="{_su_number(py)}" '
            f'text-anchor="middle" dominant-baseline="central" '
            f'font-family="Arial,Helvetica,sans-serif" font-size="19" '
            f'font-weight="700" fill="#2B2B2B" '
            f'textLength="{27 if value > 9 else 14}" '
            f'lengthAdjust="spacingAndGlyphs">{text}</text>')
    # --- minute dial (0..30 min, 30 on top)
    out.append(f'<g class="su-minblatt">')
    for i in range(60):
        w = i * 6.0
        large = (i % 5 == 0)
        strahl = 1.35 if large else 0.9
        color = '#6E6A64' if large else '#B4AEA6'
        out.append(
            f'<circle cx="{_su_number(SU_CX)}" '
            f'cy="{_su_number(SU_MIN_CY - SU_MIN_R_RING)}" '
            f'r="{strahl}" fill="{color}" '
            f'transform="rotate({_su_number(w)} {_su_number(SU_CX)} '
            f'{_su_number(SU_MIN_CY)})"/>')
    for i in range(6):
        value = (i + 1) * 5                      # 5,10,15,20,25,30
        a = math.radians(value * 12.0)
        px = SU_CX + SU_MIN_R_NUMBER * math.sin(a)
        py = SU_MIN_CY - SU_MIN_R_NUMBER * math.cos(a)
        out.append(
            f'<text x="{_su_number(px)}" y="{_su_number(py)}" '
            f'text-anchor="middle" dominant-baseline="central" '
            f'font-family="Arial,Helvetica,sans-serif" font-size="11.5" '
            f'font-weight="700" fill="#3A3A3A">{value}</text>')
    # Minutenzeiger (eigene Gruppe, JS dreht sie)
    out.append(
        f'<g class="su-min"><line x1="{_su_number(SU_CX)}" '
        f'y1="{_su_number(SU_MIN_CY)}" x2="{_su_number(SU_CX)}" '
        f'y2="{_su_number(SU_MIN_CY - SU_MIN_LEN)}" stroke="#2B2B2B" '
        f'stroke-width="{_su_number(SU_MIN_W)}" stroke-linecap="round"/>'
        f'<circle cx="{_su_number(SU_CX)}" cy="{_su_number(SU_MIN_CY)}" r="3.4" '
        f'fill="#2B2B2B"/></g>')
    out.append('</g>')
    # second hand last: lies above everything
    out.append(
        f'<g class="su-sek"><line x1="{_su_number(SU_CX)}" '
        f'y1="{_su_number(SU_CY + 8)}" x2="{_su_number(SU_CX)}" '
        f'y2="{_su_number(SU_CY - SU_SEK_LEN)}" stroke="#B23F27" '
        f'stroke-width="{_su_number(SU_SEK_W + 1.0)}" stroke-linecap="round"/>'
        f'<line x1="{_su_number(SU_CX)}" y1="{_su_number(SU_CY + 8)}" '
        f'x2="{_su_number(SU_CX)}" y2="{_su_number(SU_CY - SU_SEK_LEN)}" '
        f'stroke="#D0522F" stroke-width="{_su_number(SU_SEK_W - 0.9)}" '
        f'stroke-linecap="round"/>'
        f'<circle cx="{_su_number(SU_CX)}" cy="{_su_number(SU_CY)}" '
        f'r="{_su_number(SU_HUB)}" fill="#B23F27"/>'
        f'<circle cx="{_su_number(SU_CX)}" cy="{_su_number(SU_CY)}" '
        f'r="{_su_number(SU_HUB - 1.6)}" fill="#D9775B"/></g>')
    out.append('</g>')          # close the dial (otherwise the digital
    return ''.join(out)         # panel and buttons land INSIDE the analogue dial)


def _su_face_digital(uid, visible='analog'):
    """Dark dial with LCD plate, MIN/SEC label."""
    x, y, w, h = SU_LCD['x'], SU_LCD['y'], SU_LCD['w'], SU_LCD['h']
    st = '' if visible == 'digital' else ' style="display:none"'
    out = [f'<g class="su-digital"{st}>']
    out.append(
        f'<rect x="{_su_number(x)}" y="{_su_number(y)}" width="{_su_number(w)}" '
        f'height="{_su_number(h)}" rx="6" fill="url(#su_lcd_{uid})" '
        f'stroke="#8E93A2" stroke-width="1.1"/>')
    out.append(
        f'<rect x="{_su_number(x + 3)}" y="{_su_number(y + 3)}" '
        f'width="{_su_number(w - 6)}" height="{_su_number(h - 6)}" rx="4.5" '
        f'fill="none" stroke="#B9BEC9" stroke-width="0.8"/>')
    # four digits + separator: MM.SS
    # The gap BETWEEN the digits stays tight (5), the one between the two
    # PAIRS is clearly wider (TGAP). Otherwise wide digits touch
    # (0, 8, 9) the separator dot and the value is hard for children to read
    #.
    zw, zh, gap = 29.0, 45.0, 5.0
    tgap = 16.0
    gesamt = 4 * zw + 2 * gap + tgap + 8.0
    x0 = SU_LCD['x'] + (w - gesamt) / 2.0 + 1.0
    y0 = y + 10.0
    xm = x0
    for i in range(2):
        out.append(_su_digits(xm, y0, zw, zh))
        xm += zw + gap
    # separator: CENTRE of the wide gap, on the baseline
    xm += tgap
    out.append(f'<circle class="su-trenner" cx="{_su_number(xm - tgap / 2)}" '
               f'cy="{_su_number(y0 + zh - 1.5)}" r="2.9" fill="#26263a"/>')
    for i in range(2):
        out.append(_su_digits(xm, y0, zw, zh))
        xm += zw + gap
    # MIN / SEC below the digits (as in the original: own label)
    out.append(
        f'<text class="su-lcdlbl" x="{_su_number(round(x + w * 0.20))}" '
        f'y="{_su_number(y + h - 8)}" text-anchor="middle" '
        f'font-family="Arial,Helvetica,sans-serif" font-size="8" '
        f'font-weight="700" fill="#3A3A48" '
        f'data-i18n="su_lcdmin">MIN</text>')
    out.append(
        f'<text class="su-lcdlbl" x="{_su_number(round(x + w * 0.72))}" '
        f'y="{_su_number(y + h - 8)}" text-anchor="middle" '
        f'font-family="Arial,Helvetica,sans-serif" font-size="8" '
        f'font-weight="700" fill="#3A3A48" '
        f'data-i18n="su_lcdsek">SEK</text>')
    out.append(
        f'<line x1="{_su_number(x + w * 0.10)}" y1="{_su_number(y + h - 17)}" '
        f'x2="{_su_number(x + w * 0.90)}" y2="{_su_number(y + h - 17)}" '
        f'stroke="#8E93A2" stroke-width="0.7"/>')
    out.append('</g>')
    return ''.join(out)


def _su_button_start():
    """Centred top button (start/stop) -- cone + crown of chrome."""
    k = SU_KRONE
    return (
        f'<g class="su-taste su-start" data-su-cmd="start" '
        f'tabindex="0" role="button">'
        f'<title data-i18n="su_start">Start/Stopp</title>'
        # Hals
        f'<rect x="{_su_number(k["nx"])}" y="{_su_number(k["ny"])}" '
        f'width="{_su_number(k["nw"])}" height="{_su_number(k["nh"])}" rx="3" '
        f'fill="url(#su_chrom_h)"/>'
        # crown: round cap, below it the cylinder
        f'<rect x="{_su_number(k["x"] + 6)}" y="{_su_number(k["y"] + k["h"] * 0.55)}" '
        f'width="{_su_number(k["w"] - 12)}" height="{_su_number(k["h"] * 0.8)}" '
        f'rx="4" fill="url(#su_chrom_v)" stroke="#8C95A2" '
        f'stroke-width="0.8"/>'
        f'<rect x="{_su_number(k["x"])}" y="{_su_number(k["y"])}" '
        f'width="{_su_number(k["w"])}" height="{_su_number(k["h"] * 1.15)}" '
        f'rx="{_su_number(k["h"] * 0.45)}" fill="url(#su_chrom_v2)" '
        f'stroke="#8C95A2" stroke-width="0.9"/>'
        f'<rect x="{_su_number(k["x"] + 5)}" y="{_su_number(k["y"] + 2.5)}" '
        f'width="{_su_number(k["w"] - 10)}" height="{_su_number(k["h"] * 0.42)}" '
        f'rx="{_su_number(k["h"] * 0.20)}" fill="#FFFFFF" opacity="0.55"/>'
        f'</g>')


def _su_button_reset():
    """Diagonally right of the crown: reset."""
    r = SU_RESET
    return (
        f'<g class="su-taste su-reset" data-su-cmd="reset" tabindex="0" '
        f'role="button" transform="rotate({_su_number(r["dreh"])} '
        f'{_su_number(r["cx"])} {_su_number(r["cy"] + r["h"] / 2)})">'
        f'<title data-i18n="su_reset">Zuruecksetzen</title>'
        f'<rect x="{_su_number(r["cx"] - r["w"] / 2)}" '
        f'y="{_su_number(r["cy"] - r["h"] / 2)}" width="{_su_number(r["w"])}" '
        f'height="{_su_number(r["h"])}" rx="{_su_number(r["w"] / 2)}" '
        f'fill="url(#su_chrom_v)" stroke="#8C95A2" stroke-width="0.9"/>'
        # cap on top and a highlight strip
        f'<ellipse cx="{_su_number(r["cx"])}" '
        f'cy="{_su_number(r["cy"] - r["h"] / 2 + r["w"] / 2)}" '
        f'rx="{_su_number(r["w"] / 2 - 1)}" ry="{_su_number(r["w"] / 2 - 2)}" '
        f'fill="url(#su_chrom_v2)" stroke="#8C95A2" stroke-width="0.8"/>'
        f'<rect x="{_su_number(r["cx"] - r["w"] / 2 + 4)}" '
        f'y="{_su_number(r["cy"] - r["h"] / 2 + r["w"] / 2)}" '
        f'width="{_su_number(4)}" height="{_su_number(r["h"] - r["w"])}" '
        f'rx="2" fill="#FFFFFF" opacity="0.45"/>'
        f'</g>')


def _su_zahnrad():
    """Gear on the case (right): opens the time settings."""
    z = SU_ZAHNRAD
    # gear ring: eight teeth as a star outline, inner hole via evenodd --
    # the same shape as the gear icon in the voting widget.
    r1, r2 = z['r'] * 0.78, z['r'] * 0.60
    outer = []
    for i in range(16):
        a = math.radians(i * 22.5)
        r = r1 if (i % 2 == 0) else r2
        outer.append((r * math.sin(a), -r * math.cos(a)))
    d = 'M' + ' L'.join(f'{_su_number(x)},{_su_number(y)}' for x, y in outer) + ' Z'
    loch = z['r'] * 0.30
    return (
        f'<g class="su-taste su-gear" data-su-cmd="settings" tabindex="0" '
        f'role="button" transform="translate({_su_number(z["cx"])} '
        f'{_su_number(z["cy"])})">'
        f'<title data-i18n="su_einst">Zeiteinstellungen</title>'
        f'<circle r="{_su_number(z["r"])}" fill="#2E2C36" '
        f'stroke="#8F96A2" stroke-width="1.3"/>'
        f'<path d="{d}" fill="#C9CFD8" fill-rule="evenodd"/>'
        f'<circle r="{_su_number(loch)}" fill="#2E2C36"/>'
        f'</g>')


def _su_settings(uid, tw):
    """Dialog "timer settings" -- lies BEHIND the case (as in the original,
    where the clock stands in front of the window)."""
    # Height 340: at 306 the OK/Cancel row fell below the edge. The
    # box ends at y=357, the dialog spans 8..348.
    x0, y0, w0, h0 = 20.0, 8.0, 424.0, 340.0
    sx = w0 / 428.0
    # default texts in German in the source (visible without JavaScript), `i18n`
    # overrides them on load in the browser language.
    snd_txt = {'none': 'Nichts', 'tone': 'Farbton', 'horn': 'Autohupe',
               'glass': 'zerbrochenes Glas', 'siren': 'Sirene'}
    opt = ''.join(f'<option value="{k}" data-i18n="su_snd_{k}">'
                  f'{snd_txt[k]}</option>' for k in SU_TONARTEN)
    return (
        f'<foreignObject class="su-dlgwrap" x="{_su_number(x0)}" '
        f'y="{_su_number(y0)}" width="{_su_number(w0)}" height="{_su_number(h0)}" '
        f'style="display:none">'
        f'<div xmlns="http://www.w3.org/1999/xhtml" class="su-dlg" '
        f'data-su-dlg="settings" style="--s:{sx:.4f}">'
        f'<div class="su-dlgtitel" data-i18n="su_title">Zeiteinstellungen</div>'
        f'<div class="su-dlgbody">'
        f'<div class="su-hinweis" data-i18n="su_choose">Waehlen Sie unten '
        f'einen Uhren-Typ</div>'
        f'<select class="su-sel" data-su-feld="typ">'
        f'<option value="analog" data-i18n="su_analog">Analog</option>'
        f'<option value="digital" data-i18n="su_digital">Digital</option>'
        f'</select>'
        f'<div class="su-radios">'
        f'<label><input type="radio" name="su_dir_{uid}" value="up" '
        f'data-su-feld="dir"><span data-i18n="su_up">Hochzaehlen</span>'
        f'</label>'
        f'<label><input type="radio" name="su_dir_{uid}" value="down" '
        f'data-su-feld="dir"><span data-i18n="su_down">Herunterzaehlen</span>'
        f'</label></div>'
        f'<label class="su-haken"><input type="checkbox" '
        f'data-su-feld="alarm"><span data-i18n="su_stopat">Stoppuhr stoppen '
        f'um:</span></label>'
        f'<div class="su-zeit">'
        f'<span class="su-sp"><span data-i18n="su_min">Minuten</span>'
        f'<input type="number" min="0" max="999" data-su-feld="min"></span>'
        f'<span class="su-sp"><span data-i18n="su_sek">Sekunden</span>'
        f'<input type="number" min="0" max="59" data-su-feld="sek"></span>'
        f'</div>'
        f'<div class="su-hinweis su-klein" data-i18n="su_sound">Waehlen Sie '
        f'einen Alarm Ton</div>'
        f'<div class="su-ton"><select class="su-sel" data-su-feld="sound">'
        f'{opt}</select><button type="button" class="su-knopf" '
        f'data-su-cmd="play" data-i18n="su_listen">Wiedergabe</button></div>'
        f'<div class="su-hinweis su-klein" data-i18n="su_note">Tragen Sie '
        f'enter a message below.</div>'
        f'<input type="text" class="su-text" data-su-feld="msg">'
        f'<div class="su-fuss">'
        f'<button type="button" class="su-knopf su-ok" data-su-cmd="ok" '
        f'data-i18n="su_ok">OK</button>'
        f'<button type="button" class="su-knopf" data-su-cmd="cancel" '
        f'data-i18n="su_cancel">Abbrechen</button>'
        f'</div></div></div></foreignObject>')


def _su_meldung(uid):
    """Message window at the end -- IN FRONT of the case, stays until close."""
    return (
        f'<foreignObject class="su-meldwrap" x="30" y="112" width="252" '
        f'height="118" style="display:none">'
        f'<div xmlns="http://www.w3.org/1999/xhtml" class="su-meld" '
        f'data-su-dlg="meldung">'
        f'<div class="su-meldtext" data-su-msg></div>'
        f'<button type="button" class="su-knopf" data-su-cmd="close" '
        f'data-i18n="su_close">Schliessen</button></div></foreignObject>')


def _stopwatch(o, tw):
    """Stopwatch reproduction: draw the device, behaviour as data attributes.

    All settings come from the stored widget state (`<timerWidget .../>` in
    `<State>`): clock type, direction, alarm on/off, alarm time, alarm tone,
    message and start time. The dialog continues in the browser; nothing is
    written back (as with all add-ons)."""
    attr = dict(tw.attrib) if tw is not None else {}
    typ = 'digital' if (attr.get('clockType') or '').lower().startswith('dig') \
        else 'analog'
    runter = (attr.get('isCountDown') or 'false').strip().lower() == 'true'
    alarm_an = (attr.get('alarmEnabled') or 'false').strip().lower() == 'true'
    hours = int(num(attr.get('alarmHours')) or 0)
    minutes = int(num(attr.get('alarmMins')) or 0)
    seconds = int(num(attr.get('alarmSecs')) or 0)
    alarm_ms = ((hours * 60 + minutes) * 60 + seconds) * 1000
    start_ms = ((int(num(attr.get('timeHours')) or 0) * 60
                 + int(num(attr.get('timeMins')) or 0)) * 60
                + int(num(attr.get('timeSecs')) or 0)) * 1000
    # When counting down the set time ("stop the stopwatch at")
    # is also the start value -- in the photo "Timer 90 sec" the clock stands at
    # 1:30 before the start, i.e. exactly this value.
    if runter and alarm_ms:
        start_ms = alarm_ms
    tone = SU_CHIME.get((attr.get('alarmChime') or 'sound_1').strip(), 'tone')
    text = (attr.get('alarmText') or '').strip()
    uid = (o.el.get('Id') or 'su').replace('-', '')[:10]
    s = min(o.w / SU_W, o.h / SU_H)        # KeepAspectRatio: gleiche Skala
    dx = (o.w - SU_W * s) / 2.0
    dy = (o.h - SU_H * s) / 2.0
    o.report['stopwatch'] = o.report.get('stopwatch', 0) + 1
    o.report.setdefault('_su_tones', set()).add(tone if tone != 'none' else 'tone')

    defs = (f'<defs>'
            f'<radialGradient id="su_case_{uid}" cx="0.42" cy="0.28" '
            f'r="0.78">'
            f'<stop offset="0" stop-color="#F8E6D0"/>'
            f'<stop offset="0.30" stop-color="#EDA973"/>'
            f'<stop offset="0.62" stop-color="#D2601F"/>'
            f'<stop offset="0.86" stop-color="#B0440F"/>'
            f'<stop offset="1" stop-color="#8E3208"/></radialGradient>'
            f'<linearGradient id="su_chrom_v" x1="0" y1="0" x2="0" y2="1">'
            f'<stop offset="0" stop-color="#F2F5F8"/>'
            f'<stop offset="0.35" stop-color="#C3CAD4"/>'
            f'<stop offset="0.7" stop-color="#9BA4B1"/>'
            f'<stop offset="1" stop-color="#D6DCE4"/></linearGradient>'
            f'<linearGradient id="su_chrom_v2" x1="0" y1="0" x2="0" y2="1">'
            f'<stop offset="0" stop-color="#FFFFFF"/>'
            f'<stop offset="0.45" stop-color="#D6DCE5"/>'
            f'<stop offset="1" stop-color="#A9B2BF"/></linearGradient>'
            f'<linearGradient id="su_chrom_h" x1="0" y1="0" x2="1" y2="0">'
            f'<stop offset="0" stop-color="#8F98A5"/>'
            f'<stop offset="0.3" stop-color="#DCE2E9"/>'
            f'<stop offset="0.75" stop-color="#A6AFBB"/>'
            f'<stop offset="1" stop-color="#7C8592"/></linearGradient>'
            f'<linearGradient id="su_ring_{uid}" x1="0.15" y1="0" x2="0.85" '
            f'y2="1">'
            f'<stop offset="0" stop-color="#FBFCFD"/>'
            f'<stop offset="0.45" stop-color="#C9D0D8"/>'
            f'<stop offset="0.75" stop-color="#7E8794"/>'
            f'<stop offset="1" stop-color="#E7EBF0"/></linearGradient>'
            f'<radialGradient id="su_face_{uid}" cx="0.5" cy="0.42" r="0.62">'
            f'<stop offset="0" stop-color="#FFFFFF"/>'
            f'<stop offset="0.75" stop-color="#FDFBF7"/>'
            f'<stop offset="1" stop-color="#EFE7DC"/></radialGradient>'
            f'<radialGradient id="su_dark_{uid}" cx="0.45" cy="0.35" r="0.7">'
            f'<stop offset="0" stop-color="#4A4653"/>'
            f'<stop offset="0.7" stop-color="#3A3742"/>'
            f'<stop offset="1" stop-color="#2B2933"/></radialGradient>'
            f'<linearGradient id="su_lcd_{uid}" x1="0" y1="0" x2="0" y2="1">'
            f'<stop offset="0" stop-color="#E7E9EE"/>'
            f'<stop offset="0.5" stop-color="#D3D6DE"/>'
            f'<stop offset="1" stop-color="#C3C7D1"/></linearGradient>'
            f'</defs>')
    parts = [f'<g class="su" data-su="1" data-uid="{uid}" '
             f'data-mode="{typ}" data-dir="{"down" if runter else "up"}" '
             f'data-alarm="{"1" if alarm_an else "0"}" '
             f'data-alarmms="{alarm_ms}" data-startms="{start_ms}" '
             f'data-sound="{tone}" data-msg="{esc(text)}" '
             f'data-cx="{_su_number(SU_CX)}" data-cy="{_su_number(SU_CY)}" '
             f'data-mcy="{_su_number(SU_MIN_CY)}" '
             f'data-mcy="{_su_number(SU_MIN_CY)}" '
             f'data-w="{_su_number(o.w)}" data-h="{_su_number(o.h)}">',
             defs,
             f'<g transform="translate({_su_number(dx)} {_su_number(dy)}) '
             f'scale({s:.5f})">']
    # --- case
    parts.append(
        f'<circle class="su-gehaeuse" cx="{_su_number(SU_CX)}" '
        f'cy="{_su_number(SU_CY)}" r="{_su_number(SU_R_CASE)}" '
        f'fill="url(#su_case_{uid})"/>')
    parts.append(
        f'<circle cx="{_su_number(SU_CX)}" cy="{_su_number(SU_CY)}" '
        f'r="{_su_number(SU_R_CASE - 5)}" fill="none" stroke="#FFFFFF" '
        f'opacity="0.30" stroke-width="3"/>')
    parts.append(
        f'<circle cx="{_su_number(SU_CX)}" cy="{_su_number(SU_CY)}" '
        f'r="{_su_number(SU_R_BEZEL)}" fill="url(#su_ring_{uid})" '
        f'stroke="#6F7682" stroke-width="0.8"/>')
    # Both faces are in the SVG; which one is visible is decided by
    # `suGesicht` (switch in the dialog). Only this way the clock type
    # switch in the browser without rebuilding.
    visible = 'digital' if typ == 'digital' else 'analog'
    parts.append(
        f'<circle class="su-hell" cx="{_su_number(SU_CX)}" '
        f'cy="{_su_number(SU_CY)}" r="{_su_number(SU_R_DIAL)}" '
        f'fill="url(#su_face_{uid})" stroke="#8A9099" stroke-width="1.2" '
        f'style="display:{"none" if visible == "digital" else "inline"}"/>')
    parts.append(
        f'<circle class="su-dunkel" cx="{_su_number(SU_CX)}" '
        f'cy="{_su_number(SU_CY)}" r="{_su_number(SU_R_DIAL)}" '
        f'fill="url(#su_dark_{uid})" stroke="#5A5560" stroke-width="1.2" '
        f'style="display:{"inline" if visible == "digital" else "none"}"/>')
    parts.append(_su_face_analog(uid, visible))
    parts.append(_su_face_digital(uid, visible))
    parts.append(_su_button_reset())
    parts.append(_su_button_start())
    parts.append(_su_zahnrad())
    # The settings dialog lies IN FRONT of the clock: in the original it is a
    # separate window left of the device -- in our page image
    # the clock would otherwise cover the controls (in the box there is no
    # room for 428 units next to the case). Look unchanged, only the
    # Ebene getauscht.
    parts.append(_su_settings(uid, tw))
    parts.append('</g>')                    # scaling
    parts.append(_su_meldung(uid))
    parts.append('</g>')
    return parts


# ================================================== Uhr (Clock.swf)
# one sample page 4: REAL clock -- it shows the current local time and can be
# set to another time zone. (The teaching clock `JudyClock.swf` is page 5
# and not part of this.)
#
# Box size = stage: `Clock.swf` has a SWF-RECT of 7200 x 8620 twips,
# i.e. 360 x 431 px -- exactly the widget box (Left 332 / Top 72.5). So
# therefore drawn 1:1 in box units, no conversion.
#
# dimensions from the captures: the device is in both
# captures 918 x 880 px (case diameter 880 px); relative to the box width
# 360 that is 0.3922 units per pixel:
# case outside 172.5 · chrome ring 152.5..141 · dial 129.5
# ticks 140.5..131 (every 5th) resp. 140.5..136 · digit centre 108
# hour hand 52 x 9 · minute hand 101 x 7 · second hand 131 x 3
# gear (settings) centre (333, 133), r 20
# LCD 241 x 82, centre (180, 209.5) -- in the photo it sits 6 units above
# the case centre.
CL_W, CL_H = 360.0, 431.0
CL_CX, CL_CY = 180.0, 215.5
CL_R_CASE = 172.5                  # gruenes Gehaeuse
# chrome ring 142..149.5 and dial 126: scanned finely on the photo at 9 o'clock
# (Chrom 361..380 px, Blatt bis 320 px, Teilstriche 322..350 px).
CL_R_BEZEL = 149.5                 # chrome ring outside (sits ON the case)
CL_R_BEZEL_IN = 142.0
CL_R_DIAL = 126.0                  # helles Zifferblatt (Ticks liegen davor)
CL_R_DUNKEL = 142.0                # dark glass (digital): up to the ring,
                                   # otherwise a green strip stayed visible
                                   #
CL_R_TAST = 137.0                  # Teilstrich-Aussenkante
CL_TAST_LANG, CL_TAST_SHORT = 9.5, 4.5
CL_R_NUMBER = 109.0                  # centre of the hour numbers
CL_STD_LEN, CL_STD_W = 52.0, 9.0
CL_MIN_LEN, CL_MIN_W = 101.0, 7.0
CL_SEK_LEN, CL_SEK_W = 131.0, 3.0
CL_HUB = 10.5
CL_ZAHNRAD = dict(cx=333.0, cy=133.0, r=20.0)
CL_LCD = dict(x=59.5, y=168.5, w=241.0, h=82.0)
# sounds: the original offers "None / Siren / Broken glass /
# car horn" in the menu -- the same three tones as
# for the stopwatch, synthesised here via `_su_wav`.
CL_CHIME = {'none': 'none', 'siren': 'siren', 'glass': 'glass',
            'horn': 'horn',
            # stored values of the .etng (order of the menu)
            'sound_1': 'siren', 'sound_2': 'glass', 'sound_3': 'horn',
            'sound_4': 'horn'}
# time zones: keys and place names live in `Clock.swf` (GMT-12..GMT+12,
# half hours at -4:30, +5:30, +6:30, +9:30). "Local time" is index -1 and
# means: system time of the machine.
CL_ZONEN = (
    (-720, '(GMT-12:00) Datumsgrenze West',
     '(GMT-12:00) International Date Line West'),
    (-660, '(GMT-11:00) Midway, Samoa', '(GMT-11:00) Midway Island, Samoa'),
    (-600, '(GMT-10:00) Hawaii', '(GMT-10:00) Hawaii'),
    (-540, '(GMT-9:00) Alaska', '(GMT-9:00) Alaska'),
    (-480, '(GMT-8:00) Pazifikzeit (USA, Kanada)',
     '(GMT-8:00) Pacific time (US and Canada)'),
    (-420, '(GMT-7:00) Rocky-Mountain-Zeit (USA, Kanada)',
     '(GMT-7:00) Mountain time (US and Canada)'),
    (-360, '(GMT-6:00) Zentralzeit (USA, Kanada)',
     '(GMT-6:00) Central time (US and Canada)'),
    (-300, '(GMT-5:00) Ostzeit (USA, Kanada)',
     '(GMT-5:00) Eastern time (US and Canada)'),
    (-270, '(GMT-4:30) Caracas', '(GMT-4:30) Caracas'),
    (-240, '(GMT-4:00) Georgetown, La Paz, San Juan',
     '(GMT-4:00) Georgetown, La Paz, San Juan'),
    (-180, '(GMT-3:00) Buenos Aires, Groenland, Brasilia',
     '(GMT-3:00) Buenos Aires, Greenland, Brasilia'),
    (-120, '(GMT-2:00) Mittelatlantik', '(GMT-2:00) Mid Atlantic'),
    (-60, '(GMT-1:00) Kap Verde, Azoren', '(GMT-1:00) Cape verde, Azores'),
    (0, '(GMT) Dublin, Edinburgh, Lissabon, London',
     '(GMT) Dublin, Edinburgh, Lisbon, London'),
    (60, '(GMT+1:00) Amsterdam, Rom, Paris, Berlin, Madrid',
     '(GMT+1:00) Amsterdam, Rome, Paris, Berlin, Madrid'),
    (120, '(GMT+2:00) Athen, Bukarest, Istanbul, Kairo',
     '(GMT+2:00) Athens, Bucharest, Istanbul, Cairo'),
    (180, '(GMT+3:00) Bagdad', '(GMT+3:00) Baghdad'),
    (240, '(GMT+4:00) Abu Dhabi, VAE', '(GMT+4:00) Abu Dhabi, UAE'),
    (300, '(GMT+5:00) Islamabad, Karatschi, Taschkent',
     '(GMT+5:00) Islamabad, Karachi, Tashkent'),
    (330, '(GMT+5:30) Mumbai, New Delhi', '(GMT+5:30) Mumbai, New Delhi'),
    (360, '(GMT+6:00) Astana, Dhaka', '(GMT+6:00) Astana, Dhaka'),
    (390, '(GMT+6:30) Yangon', '(GMT+6:30) Yangon'),
    (420, '(GMT+7:00) Bangkok, Jakarta', '(GMT+7:00) Bangkok, Jakarta'),
    (480, '(GMT+8:00) Kuala Lumpur, Singapur, Perth',
     '(GMT+8:00) Kuala Lumpur, Singapore, Perth'),
    (540, '(GMT+9:00) Osaka, Tokio, Seoul', '(GMT+9:00) Osaka, Tokyo, Seoul'),
    (570, '(GMT+9:30) Adelaide, Darwin', '(GMT+9:30) Adelaide, Darwin'),
    (600, '(GMT+10:00) Brisbane, Canberra, Melbourne, Sydney',
     '(GMT+10:00) Brisbane, Canberra, Melbourne, Sydney'),
    (660, '(GMT+11:00) Salomonen', '(GMT+11:00) Solomon Islands'),
    (720, '(GMT+12:00) Auckland, Wellington, Fidschi',
     '(GMT+12:00) Auckland, Wellington, Fiji'),
)


def _cl_zone_options(zone):
    """Time zone options -- German labels in the source, the other languages
    come from data-tz-<language> via JavaScript."""
    out = ['<option value="-1" data-i18n="cl_local">Ortszeit</option>']
    for minutes, de, en in CL_ZONEN:
        out.append(f'<option value="{minutes}" data-tz-de="{esc(de)}" '
                   f'data-tz-en="{esc(en)}" data-tz-fr="{esc(en)}" '
                   f'data-tz-es="{esc(en)}"'
                   + (' selected' if minutes == zone else '') + f'>{esc(de)}'
                   f'</option>')
    return ''.join(out)


def _cl_face_analog(uid):
    """Light dial: ticks, hour numbers, three hands."""
    out = ['<g class="cl-analog">']
    # Light track between dial and chrome ring: the ticks lie on it
    # (on the photo they do NOT sit on the cream of the face).
    out.append(
        f'<circle cx="{_su_number(CL_CX)}" cy="{_su_number(CL_CY)}" '
        f'r="{_su_number(CL_R_BEZEL_IN)}" fill="#FCFBF6"/>')
    for i in range(60):
        w = i * 6.0
        large = (i % 5 == 0)
        r1 = CL_R_TAST - (CL_TAST_LANG if large else CL_TAST_SHORT)
        width = 2.4 if large else 1.0
        color = '#3D3D3D' if large else '#9A9A9A'
        out.append(
            f'<line transform="rotate({_su_number(w)} {_su_number(CL_CX)} '
            f'{_su_number(CL_CY)})" x1="{_su_number(CL_CX)}" '
            f'y1="{_su_number(CL_CY - CL_R_TAST)}" x2="{_su_number(CL_CX)}" '
            f'y2="{_su_number(CL_CY - r1)}" stroke="{color}" '
            f'stroke-width="{_su_number(width)}" stroke-linecap="butt"/>')
    # Hour numbers 1..12 -- UPRIGHT as in the original; only the
    # position follows the hour angle.
    # follows the hour angle.
    for i in range(1, 13):
        w = i * 30.0
        a = math.radians(w)
        px = _su_number(CL_CX + CL_R_NUMBER * math.sin(a))
        py = _su_number(CL_CY - CL_R_NUMBER * math.cos(a))
        out.append(
            f'<text class="cl-zahl" x="{px}" y="{py}" text-anchor="middle" '
            f'dominant-baseline="central" font-family="Arial,Helvetica,'
            f'sans-serif" font-size="31" font-weight="700" fill="#3A3A3A"'
            f'>{i}</text>')
    out.append(
        f'<g class="cl-std"><line x1="{_su_number(CL_CX)}" '
        f'y1="{_su_number(CL_CY + 12)}" x2="{_su_number(CL_CX)}" '
        f'y2="{_su_number(CL_CY - CL_STD_LEN)}" stroke="#2B2B2B" '
        f'stroke-width="{_su_number(CL_STD_W)}" stroke-linecap="round"/></g>')
    out.append(
        f'<g class="cl-min"><line x1="{_su_number(CL_CX)}" '
        f'y1="{_su_number(CL_CY + 12)}" x2="{_su_number(CL_CX)}" '
        f'y2="{_su_number(CL_CY - CL_MIN_LEN)}" stroke="#2B2B2B" '
        f'stroke-width="{_su_number(CL_MIN_W)}" stroke-linecap="round"/></g>')
    out.append('</g>')
    # second hand above everything -- own group OUTSIDE the analog block
    # (the JavaScript hides it together with the analog block in digital mode).
    out.append(
        f'<g class="cl-sek"><line x1="{_su_number(CL_CX)}" '
        f'y1="{_su_number(CL_CY + 16)}" x2="{_su_number(CL_CX)}" '
        f'y2="{_su_number(CL_CY - CL_SEK_LEN)}" stroke="#C0502F" '
        f'stroke-width="{_su_number(CL_SEK_W)}" stroke-linecap="round"/>'
        f'<circle cx="{_su_number(CL_CX)}" cy="{_su_number(CL_CY)}" '
        f'r="{_su_number(CL_HUB)}" fill="#C0502F"/>'
        f'<circle cx="{_su_number(CL_CX)}" cy="{_su_number(CL_CY)}" '
        f'r="{_su_number(CL_HUB - 3)}" fill="#E07A4E"/></g>')
    return ''.join(out)


def _cl_face_digital(uid):
    """Dark dial with LCD plate and six seven-segment digits."""
    x, y, w, h = CL_LCD['x'], CL_LCD['y'], CL_LCD['w'], CL_LCD['h']
    out = ['<g class="cl-digital">']
    out.append(
        f'<rect x="{_su_number(x)}" y="{_su_number(y)}" width="{_su_number(w)}" '
        f'height="{_su_number(h)}" rx="7" fill="url(#cl_lcd_{uid})" '
        f'stroke="#8E93A2" stroke-width="1.4"/>')
    out.append(
        f'<rect x="{_su_number(x + 4)}" y="{_su_number(y + 4)}" '
        f'width="{_su_number(w - 8)}" height="{_su_number(h - 8)}" rx="5" '
        f'fill="none" stroke="#B9BEC9" stroke-width="0.9"/>')
    # six digits, two colons: [HH]:[MM]:[SS]
    zw, zh, gap, dgap = 29.0, 45.0, 5.0, 13.0
    gesamt = 6 * zw + 4 * gap + 2 * dgap
    x0 = x + (w - gesamt) / 2.0
    y0 = y + (h - zh) / 2.0 - 1.0
    xm = x0
    for paar in range(3):
        for i in range(2):
            out.append(_su_digits(xm, y0, zw, zh))
            xm += zw + (gap if i == 0 else 0.0)
        if paar < 2:
            xm += dgap
            out.append(
                f'<circle class="cl-dopp" cx="{_su_number(xm - dgap / 2)}" '
                f'cy="{_su_number(y0 + zh * 0.30)}" r="4.0" fill="#26263a"/>'
                f'<circle class="cl-dopp" cx="{_su_number(xm - dgap / 2)}" '
                f'cy="{_su_number(y0 + zh * 0.70)}" r="4.0" fill="#26263a"/>')
    # AM/PM only in the 12-hour display (the original
    # does not, but without a marker 12 h is ambiguous). Small
    # bottom right in the plate, there is room between digits and edge.
    out.append(
        f'<text class="cl-ampm" x="{_su_number(x0 + gesamt)}" '
        f'y="{_su_number(y0 + zh + 11)}" text-anchor="end" '
        f'font-family="Arial,Helvetica,sans-serif" font-size="9.5" '
        f'font-weight="700" fill="#3A3A48" style="display:none">AM</text>')
    out.append('</g>')
    return ''.join(out)


def _cl_zahnrad():
    """Gear at the top right of the case: opens the time settings."""
    z = CL_ZAHNRAD
    r1, r2 = z['r'] * 0.80, z['r'] * 0.62
    outer = []
    for i in range(16):
        a = math.radians(i * 22.5)
        rr = r1 if (i % 2 == 0) else r2
        outer.append((rr * math.sin(a), -rr * math.cos(a)))
    d = 'M' + ' L'.join(f'{_su_number(a)},{_su_number(b)}'
                        for a, b in outer) + ' Z'
    loch = z['r'] * 0.30
    # chrome case sits diagonally on the case (as in the photo: 2 o'clock position)
    # ROUND, not oval.
    return (
        f'<g class="cl-gearwrap" transform="rotate(-24 {_su_number(z["cx"])} '
        f'{_su_number(z["cy"])})">'
        f'<circle cx="{_su_number(z["cx"])}" cy="{_su_number(z["cy"])}" '
        f'r="{_su_number(z["r"] + 11)}" '
        f'fill="#C7D0DB" stroke="#98A2B0" stroke-width="1"/></g>'
        f'<g class="cl-taste cl-gear" data-cl-cmd="settings" tabindex="0" '
        f'role="button" transform="translate({_su_number(z["cx"])} '
        f'{_su_number(z["cy"])})">'
        f'<title data-i18n="cl_einst">Zeiteinstellungen</title>'
        f'<circle r="{_su_number(z["r"])}" fill="#2E2C36" stroke="#8F96A2" '
        f'stroke-width="1.3"/>'
        f'<path d="{d}" fill="#C9CFD8" fill-rule="evenodd"/>'
        f'<circle r="{_su_number(loch)}" fill="#2E2C36"/></g>')


def _cl_dialog(uid, typ, zone, tone):
    """Dialog "Zeiteinstellungen" (Uhrtyp, Klang, Zeitzone, Vorschau)."""
    # The dialog lies ABOVE the clock (in the original it stands as its own window
    # next to it; there is no room in the box). Height 300: with less,
    # OK/Cancel fall below the edge.
    x0, y0, w0, h0 = 10.0, 30.0, 340.0, 300.0
    sx = w0 / 340.0
    opts_typ = ''.join(
        f'<option value="{k}" data-i18n="cl_{k}"'
        + (' selected' if k == typ else '') + f'>{t}</option>'
        for k, t in (('analog', 'Analog'),
                     ('digital12', 'Digital 12 Stunden'),
                     ('digital24', 'Digital 24 Stunden')))
    opts_tone = ''.join(
        f'<option value="{k}" data-i18n="cl_snd_{k}"'
        + (' selected' if k == tone else '') + f'>{t}</option>'
        for k, t in (('none', 'Nichts'), ('siren', 'Sirene'),
                     ('glass', 'Zerbrochenes Glas'), ('horn', 'Autohupe')))
    # Preview WITHOUT a nested <svg>: an own <svg> inside the foreignObject
    # made the test tool cut the file at the wrong place
    # (`<svg...</svg>` regex) -- and hands are only three anyway
    # rotated rectangles (CSS).
    return (
        f'<foreignObject class="cl-dlgwrap" x="{_su_number(x0)}" '
        f'y="{_su_number(y0)}" width="{_su_number(w0)}" height="{_su_number(h0)}" '
        f'style="display:none">'
        f'<div xmlns="http://www.w3.org/1999/xhtml" class="su-dlg cl-dlg" '
        f'data-cl-dlg="settings" style="--s:{sx:.4f}">'
        f'<div class="su-dlgtitel" data-i18n="cl_title">Zeiteinstellungen'
        f'</div>'
        f'<div class="su-dlgbody">'
        f'<label class="su-hinweis" for="cl_typ_{uid}" data-i18n="cl_type">'
        f'W\u00e4hlen Sie einen Uhrtyp:</label>'
        f'<select class="su-sel" id="cl_typ_{uid}" data-cl-feld="typ">'
        f'{opts_typ}</select>'
        f'<label class="su-hinweis" for="cl_ton_{uid}" data-i18n="cl_chime">'
        f'einen Klang ausw\u00e4hlen:</label>'
        f'<div class="su-ton"><select class="su-sel" id="cl_ton_{uid}" '
        f'data-cl-feld="chime">{opts_tone}</select>'
        f'<button type="button" class="su-knopf" data-cl-cmd="play" '
        f'data-i18n="cl_play">Wiedergabe</button></div>'
        f'<label class="su-hinweis" for="cl_zone_{uid}" data-i18n="cl_zone">'
        f'W\u00e4hlen Sie eine Zeitzone aus.:</label>'
        f'<select class="su-sel cl-zonesel" id="cl_zone_{uid}" '
        f'data-cl-feld="zone">{_cl_zone_options(zone)}</select>'
        f'<div class="cl-pvrow"><span class="su-hinweis" '
        f'data-i18n="cl_preview">Vorschau:</span>'
        f'<div class="cl-pvbox">'
        f'<div class="cl-pv"><span class="cl-pv-h cl-pv-std"></span>'
        f'<span class="cl-pv-h cl-pv-min"></span>'
        f'<span class="cl-pv-h cl-pv-sek"></span>'
        f'<i class="cl-pv-hub"></i></div>'
        # Digital preview: appears as soon as 12/24 h is chosen in the dialog
        # (the preview always showed a dial).
        f'<div class="cl-pv-dig" style="display:none">'
        f'<span class="cl-pv-zeit">--:--:--</span>'
        f'<span class="cl-pv-apm"></span></div>'
        f'</div></div>'
        f'<div class="su-fuss">'
        f'<button type="button" class="su-knopf su-ok" data-cl-cmd="ok" '
        f'data-i18n="su_ok">OK</button>'
        f'<button type="button" class="su-knopf" data-cl-cmd="cancel" '
        f'data-i18n="su_cancel">Abbrechen</button>'
        f'</div></div></div></foreignObject>')


def _clock(o, cl):
    """Clock reproduction (Clock.swf): real clock with time zone, analog or digital.

    The stored state `<clock type="analogue" timeZoneIndex="-1" chime="none"/>`
    provides clock type, time zone (-1 = local time = system time) and the hour
    chime. Everything else is changed by the dialog in the browser."""
    attr = dict(cl.attrib) if cl is not None else {}
    raw = (attr.get('type') or 'analogue').strip().lower()
    if raw.startswith('digital12') or raw in ('digital_12', 'digital12hour'):
        typ = 'digital12'
    elif raw.startswith('dig'):
        typ = 'digital24'
    else:
        typ = 'analog'
    zone = int(num(attr.get('timeZoneIndex')) or -1)
    tone = CL_CHIME.get((attr.get('chime') or 'none').strip(), 'none')
    uid = (o.el.get('Id') or 'cl').replace('-', '')[:10]
    s = min(o.w / CL_W, o.h / CL_H)         # KeepAspectRatio: gleiche Skala
    dx = (o.w - CL_W * s) / 2.0
    dy = (o.h - CL_H * s) / 2.0
    o.report['clock'] = o.report.get('clock', 0) + 1
    o.report.setdefault('_su_tones', set()).add(
        tone if tone != 'none' else 'siren')
    defs = (f'<defs>'
            f'<radialGradient id="cl_case_{uid}" cx="0.38" cy="0.22" '
            f'r="0.85">'
            f'<stop offset="0" stop-color="#D6E8A6"/>'
            f'<stop offset="0.32" stop-color="#AFD26C"/>'
            f'<stop offset="0.72" stop-color="#8CBB46"/>'
            f'<stop offset="1" stop-color="#6E9C2E"/></radialGradient>'
            f'<linearGradient id="cl_ring_{uid}" x1="0.15" y1="0" x2="0.85" '
            f'y2="1">'
            f'<stop offset="0" stop-color="#FFFFFF"/>'
            f'<stop offset="0.30" stop-color="#C6CEDA"/>'
            f'<stop offset="0.70" stop-color="#78818F"/>'
            f'<stop offset="1" stop-color="#E8EDF3"/></linearGradient>'
            f'<radialGradient id="cl_face_{uid}" cx="0.5" cy="0.4" r="0.68">'
            f'<stop offset="0" stop-color="#FFFFFF"/>'
            f'<stop offset="0.78" stop-color="#FDFAF2"/>'
            f'<stop offset="1" stop-color="#EFE8D8"/></radialGradient>'
            f'<radialGradient id="cl_dark_{uid}" cx="0.46" cy="0.34" '
            f'r="0.72">'
            f'<stop offset="0" stop-color="#4A4756"/>'
            f'<stop offset="0.7" stop-color="#3A3744"/>'
            f'<stop offset="1" stop-color="#2C2A35"/></radialGradient>'
            f'<linearGradient id="cl_lcd_{uid}" x1="0" y1="0" x2="0" y2="1">'
            f'<stop offset="0" stop-color="#EAECF1"/>'
            f'<stop offset="0.5" stop-color="#D6D9E1"/>'
            f'<stop offset="1" stop-color="#C6CAD4"/></linearGradient>'
            f'</defs>')
    parts = [f'<g class="cl" data-cl="1" data-uid="{uid}" '
             f'data-mode="{typ}" data-zone="{zone}" data-chime="{tone}" '
             f'data-cx="{_su_number(CL_CX)}" data-cy="{_su_number(CL_CY)}" '
             f'data-w="{_su_number(o.w)}" data-h="{_su_number(o.h)}">',
             defs,
             f'<g transform="translate({_su_number(dx)} {_su_number(dy)}) '
             f'scale({s:.5f})">']
    # --- case: green ring, chrome bezel, dial
    parts.append(
        f'<circle class="cl-gehaeuse" cx="{_su_number(CL_CX)}" '
        f'cy="{_su_number(CL_CY)}" r="{_su_number(CL_R_CASE)}" '
        f'fill="url(#cl_case_{uid})"/>')
    parts.append(
        f'<circle cx="{_su_number(CL_CX)}" cy="{_su_number(CL_CY)}" '
        f'r="{_su_number(CL_R_CASE - 6)}" fill="none" stroke="#FFFFFF" '
        f'opacity="0.22" stroke-width="4"/>')
    parts.append(
        f'<circle cx="{_su_number(CL_CX)}" cy="{_su_number(CL_CY)}" '
        f'r="{_su_number((CL_R_BEZEL + CL_R_BEZEL_IN) / 2)}" '
        f'fill="none" stroke="url(#cl_ring_{uid})" '
        f'stroke-width="{_su_number(CL_R_BEZEL - CL_R_BEZEL_IN)}"/>')
    parts.append(
        f'<circle class="cl-hell" cx="{_su_number(CL_CX)}" '
        f'cy="{_su_number(CL_CY)}" r="{_su_number(CL_R_DIAL)}" '
        f'fill="url(#cl_face_{uid})" stroke="#8A9099" stroke-width="1.2" '
        f'style="display:{"none" if typ != "analog" else "inline"}"/>')
    parts.append(
        f'<circle class="cl-dunkel" cx="{_su_number(CL_CX)}" '
        f'cy="{_su_number(CL_CY)}" r="{_su_number(CL_R_DUNKEL)}" '
        f'fill="url(#cl_dark_{uid})" stroke="#5A5560" stroke-width="1.2" '
        f'style="display:{"inline" if typ != "analog" else "none"}"/>')
    parts.append(_cl_face_analog(uid))
    parts.append(_cl_face_digital(uid))
    parts.append(_cl_zahnrad())
    parts.append(_cl_dialog(uid, typ, zone, tone))
    parts.append('</g>')                    # scaling
    parts.append('</g>')
    return parts


# ================================================ Lehruhr (JudyClock)
# Reproduction of `JudyClock.swf` (one sample, page 5) -- drawn INDEPENDENTLY,
# without Flash and without a template file. Dimensions from the two
# (case 1153 px) to the box 564 x 461
# converted (factor 0.3928; case radius 226.5 units).
#
# OPERATION (variant C):
# * display = stored angles. So the file shows exactly what is in
# `<minuteAngle>`/`<hourAngle>` -- even nonsense pairs (type 1,
# free hands, as Easiteach created them).
# * FROM THE FIRST DRAG the hands are COUPLED like on a real clock:
# the hour hand follows the minute hand and vice versa 12x
# with it; stop at 0 and 720 minutes, no wrap-around.
# * angle reference: display = stored angle, NO offset. Proven on
# a sample file (7 clocks, screenshot next to it): all seven pairs
# agree within -6..+6 degrees with the image (measurement scatter), and the
# page preview in one sample itself shows 34/304 degrees for the
# stored 39/-51. Wrong was the first assumption of an offset
# of -39 degrees: it came from the two captures (9:00) -- they show
# a DIFFERENT state than the one stored in one sample.
LM_W, LM_H = 564.0, 461.0
LM_CX, LM_CY = 282.0, 230.5
LM_R = 226.5                    # Gehaeuse aussen
LM_R_INNER = 213.0              # heller Rand innen
LM_R_NUMBER = 160.8               # centre of the twelve number discs
LM_R_SCHEIBE = 28.5             # Radius einer Zahlenscheibe
LM_R_MIN_KREIS = 117.8          # gepunkteter Minutenkreis
LM_R_MIN_NUMBER = 85.6            # centre of the minute numbers
# the minute hand stops short of the hour digits (the digits reach down to
# LM_R_NUMBER - 12.7), so it never runs under them
LM_MIN_LEN, LM_MIN_W = 146.0, 24.0   # langer Zeiger (orange)
LM_STD_LEN, LM_STD_W = 88.0, 18.0    # kurzer Zeiger (dunkelrot)
LM_MIN_KOPF, LM_STD_KOPF = 23.0, 15.0     # round widening on the hand
LM_NABE = 9.4                   # white knob in the centre
LM_VERSATZ = 0.0                # stored angle IS the shown angle
LM_BUTTON = dict(cx=444.0, cy=408.0, w=88.0, h=54.0, dreh=-36.0)
LM_COLORS = {'rot': ('#F4694F', '#DC3B22', '#B42A12', '#A82A10'),
             'blau': ('#86CFEC', '#4AA6DC', '#2E86BC', '#2E7FB0'),
             'gruen': ('#AAD468', '#7FB63A', '#5E9426', '#4F8222')}
# colour per hour number: blue, green, red repeating, so the quarters
# (3, 6, 9, 12) are red. The template swaps the colours of 3 and 4
# (3 blue, 4 red); that is repaired here.
LM_SCHEIBE = {1: 'blau', 2: 'gruen', 3: 'rot', 4: 'blau', 5: 'gruen',
              6: 'rot', 7: 'blau', 8: 'gruen', 9: 'rot', 10: 'blau',
              11: 'gruen', 12: 'rot'}
# digits as PATHS, not as a font: the widget must look the same
# everywhere, even on a machine without the template's comic font.
# grid 100 x 100 (y downwards), drawn as a stroke with round caps.
LM_ZIFFERN = {
    '0': 'M50,12 C29,12 23,33 23,50 C23,67 29,88 50,88 C71,88 77,67 77,50 '
         'C77,33 71,12 50,12 Z',
    '1': 'M35,32 L56,12 L56,88',
    '2': 'M24,30 C24,8 76,8 76,30 C76,47 49,61 24,88 L78,88',
    '3': 'M24,24 C24,6 76,6 76,26 C76,43 58,49 52,50 C70,52 78,59 78,72 '
         'C78,92 24,92 24,70',
    '4': 'M62,10 L22,62 L80,62 M62,14 L62,90',
    '5': 'M74,10 L34,10 L30,46 C44,40 78,44 78,68 C78,92 30,92 24,72',
    '6': 'M70,10 C40,14 24,40 24,66 C24,88 76,88 76,66 C76,44 44,42 26,62',
    '7': 'M22,10 L78,10 L44,90',
    '8': 'M50,50 C30,50 26,10 50,10 C74,10 70,50 50,50 C28,50 24,90 50,90 '
         'C76,90 72,50 50,50',
    '9': 'M30,90 C60,86 76,60 76,34 C76,12 24,12 24,34 C24,56 56,58 74,38',
}
LM_DIGIT_DICKE = 17.0           # Strichstaerke im 100er-Raster
LM_DIGIT_SCHRITT = 58.0         # Vorschub je Ziffer (zwei Ziffern: 10..12)


def _lm_number(text, height, fill, border=None, randbreite=1.4, dicke=None):
    """Digit sequence as stroke paths, centred around (0, 0).

    `rand` draws a thicker outline below (digits on the coloured discs are
    white with a coloured edge). No font, no font metrics -- the geometry sits
    in `LM_ZIFFERN`."""
    s = height / 78.0                        # 78 grid units are the digit
    d = LM_DIGIT_DICKE if dicke is None else dicke
    n = max(1, len(text))
    out = []
    for i, ch in enumerate(text):
        path = LM_ZIFFERN.get(ch)
        if not path:
            continue
        dx = (i - (n - 1) / 2.0) * LM_DIGIT_SCHRITT * s - 50 * s
        out.append(
            f'<g transform="translate({_su_number(dx)} {_su_number(-50 * s)}) '
            f'scale({s:.4f})" fill="none" stroke-linecap="round" '
            f'stroke-linejoin="round">')
        if border:
            out.append(f'<path d="{path}" stroke="{border}" '
                       f'stroke-width="{_su_number(d + 2 * randbreite / s)}"/>')
        out.append(f'<path d="{path}" stroke="{fill}" '
                   f'stroke-width="{_su_number(d)}"/></g>')
    return ''.join(out)


def _lm_button(uid, dial):
    """Button at the bottom right of the case: show/hide the minute face."""
    k = LM_BUTTON
    r = k['w'] / 2.0

    def arrow(an, gespiegelt):
        """Circular arrow (icon of the button).

            One state = clockwise, the other = mirrored (in the original the icon
            turns its direction on toggling)."""
        rr, s, start, end = 13.0, 5.4, 0.0, 290.0
        a0, a1 = math.radians(start), math.radians(end)
        x0, y0 = rr * math.sin(a0), -rr * math.cos(a0)
        x1, y1 = rr * math.sin(a1), -rr * math.cos(a1)
        tx, ty = math.cos(a1), math.sin(a1)         # Tangente (Uhrzeigersinn)
        nx, ny = math.sin(a1), -math.cos(a1)        # radially outwards
        st = f'display:{"inline" if an else "none"}'
        tf = 'scale(-1 1)' if gespiegelt else 'translate(0 0)'
        return (
            f'<g transform="{tf}" style="{st}" fill="none">'
            f'<path d="M{_su_number(x0)},{_su_number(y0)} A{_su_number(rr)},'
            f'{_su_number(rr)} 0 1 1 {_su_number(x1)},{_su_number(y1)}" '
            f'stroke="#C2701C" stroke-width="4.6" stroke-linecap="round"/>'
            f'<path d="M{_su_number(x1 + tx * s)},{_su_number(y1 + ty * s)} '
            f'L{_su_number(x1 - tx * s * 0.2 + nx * s)},'
            f'{_su_number(y1 - ty * s * 0.2 + ny * s)} '
            f'L{_su_number(x1 - tx * s * 0.2 - nx * s)},'
            f'{_su_number(y1 - ty * s * 0.2 - ny * s)} Z" '
            f'fill="#C2701C" stroke="none"/></g>')

    return (
        f'<g class="lm-knopf" data-lm-cmd="dial" tabindex="0" role="button" '
        f'transform="translate({_su_number(k["cx"])} {_su_number(k["cy"])}) '
        f'rotate({_su_number(k["dreh"])})">'
        f'<title data-i18n="{"lm_verbergen" if dial else "lm_zeigen"}">'
        f'{"Minutenblatt verbergen" if dial else "Minutenblatt zeigen"}</title>'
        f'<rect x="{_su_number(-r)}" y="{_su_number(-k["h"] / 2)}" '
        f'width="{_su_number(k["w"])}" height="{_su_number(k["h"])}" '
        f'rx="{_su_number(k["h"] / 2)}" fill="url(#lm_body_{uid})" '
        f'stroke="#E0B23C" stroke-width="3"/>'
        f'{arrow(dial == 1, False)}'
        f'{arrow(dial != 1, True)}'
        f'</g>')


def _lehruhr(o, jc):
    """Teaching clock (JudyClock.swf): twelve coloured number discs, a minute dial
    to show/hide, two draggable hands.

    State: `<judyclock version="1.0"><minuteAngle>..</minuteAngle>
    <hourAngle>..</hourAngle><showMinuteDial>true</showMinuteDial></judyclock>`
    -- angles, not a time of day."""
    attr = dict(jc.attrib) if jc is not None else {}

    def value(name):
        """State value: with `judyclock` the values are CHILD ELEMENTS
            (`<minuteAngle>39</minuteAngle>`), not an attribute -- read both."""
        kind = jc.find(name) if jc is not None else None
        if kind is not None and (kind.text or '').strip():
            return kind.text.strip()
        return attr.get(name)

    def angle(name, default):
        try:
            return (float(str(value(name)).replace(',', '.')) + LM_VERSATZ) % 360
        except (TypeError, ValueError):
            return default

    mina = angle('minuteAngle', 0.0)
    stda = angle('hourAngle', 0.0)
    # The XML writes `showMinuteDial`, the widget model is called
    # `showMinutesDial` -- read both. Without an entry: on (template default).
    raw = value('showMinuteDial') or value('showMinutesDial') or 'true'
    dial = 1 if str(raw).strip().lower() in ('true', '1', 'yes') else 0
    uid = (o.el.get('Id') or 'lm').replace('-', '')[:10]
    sk = min(o.w / LM_W, o.h / LM_H)        # KeepAspectRatio: gleiche Skala
    dx = (o.w - LM_W * sk) / 2.0
    dy = (o.h - LM_H * sk) / 2.0
    o.report['teaching_clock'] = o.report.get('teaching_clock', 0) + 1
    defs = (f'<defs>'
            f'<radialGradient id="lm_body_{uid}" cx="0.36" cy="0.24" r="0.9">'
            f'<stop offset="0" stop-color="#FFF58C"/>'
            f'<stop offset="0.55" stop-color="#F8E860"/>'
            f'<stop offset="1" stop-color="#EFD64B"/></radialGradient>')
    for color, (hell, mittel, dunkel, _border) in LM_COLORS.items():
        defs += (f'<radialGradient id="lm_{color}_{uid}" cx="0.36" cy="0.26" '
                 f'r="0.86"><stop offset="0" stop-color="{hell}"/>'
                 f'<stop offset="0.55" stop-color="{mittel}"/>'
                 f'<stop offset="1" stop-color="{dunkel}"/></radialGradient>')
    defs += (f'<linearGradient id="lm_min_{uid}" x1="0" y1="0" x2="0" y2="1">'
             f'<stop offset="0" stop-color="#F6B25A"/>'
             f'<stop offset="1" stop-color="#E27C28"/></linearGradient>'
             f'<linearGradient id="lm_std_{uid}" x1="0" y1="0" x2="0" y2="1">'
             f'<stop offset="0" stop-color="#C4552F"/>'
             f'<stop offset="1" stop-color="#A32C18"/></linearGradient>'
             f'</defs>')
    parts = [f'<g class="lm" data-lm="1" data-uid="{uid}" '
             f'data-cx="{_su_number(LM_CX)}" data-cy="{_su_number(LM_CY)}" '
             f'data-min="{mina:.2f}" data-std="{stda:.2f}" data-dial="{dial}">',
             defs,
             f'<g class="lm-innen" transform="translate({_su_number(dx)} '
             f'{_su_number(dy)}) scale({sk:.5f})">']
    # --- case
    parts.append(
        f'<circle cx="{_su_number(LM_CX)}" cy="{_su_number(LM_CY + 6)}" '
        f'r="{_su_number(LM_R)}" fill="#000000" opacity="0.06"/>')
    parts.append(
        f'<circle class="lm-gehaeuse" cx="{_su_number(LM_CX)}" '
        f'cy="{_su_number(LM_CY)}" r="{_su_number(LM_R)}" '
        f'fill="url(#lm_body_{uid})" stroke="#E0B23C" stroke-width="3.5"/>')
    parts.append(
        # edge band: on the photo a wider, slightly darker strip lies just below
        # the edge (the case rim is curved).
        f'<circle cx="{_su_number(LM_CX)}" cy="{_su_number(LM_CY)}" '
        f'r="{_su_number(LM_R - 10)}" fill="none" stroke="#EDCE58" '
        f'stroke-width="19" opacity="0.75"/>'
        f'<circle cx="{_su_number(LM_CX)}" cy="{_su_number(LM_CY)}" '
        f'r="{_su_number(LM_R_INNER)}" fill="none" stroke="#F6E075" '
        f'stroke-width="3" opacity="0.5"/>')
    # --- twelve number discs. The COLOUR AREA lies behind the hands,
    # the DIGIT in front: on the photo the minute hand at 12 disappears
    # behind the "12" but covers the disc.
    numbers = []
    for hour in range(1, 13):
        a = math.radians(hour * 30)
        x = LM_CX + LM_R_NUMBER * math.sin(a)
        y = LM_CY - LM_R_NUMBER * math.cos(a)
        color = LM_SCHEIBE[hour]
        _, _, dunkel, border = LM_COLORS[color]
        parts.append(
            f'<circle class="lm-scheibe" cx="{_su_number(x)}" cy="{_su_number(y)}" '
            f'r="{_su_number(LM_R_SCHEIBE)}" fill="url(#lm_{color}_{uid})" '
            f'stroke="{dunkel}" stroke-width="1.5"/>')
        numbers.append(
            f'<g transform="translate({_su_number(x)} {_su_number(y)})">'
            f'{_lm_number(str(hour), 20.4, "#FFFFFF", border, 3.0)}</g>')
    # --- minute face: dotted circle and the numbers 5..55
    dial_parts = [f'<g class="lm-dial" style="display:{"inline" if dial else "none"}">',
                  # ONE dot per minute, so exactly 60. A fixed pattern used to stand
                  # here ("0.01 10.4") -- at circumference 740.1 that gave
                  # 71 dots (counted in the image: 68). Now the
                  # length is normalised: pathLength=60 makes a pattern length of 1.0
                  # exactly one dot, independent of radius and box.
                  f'<circle class="lm-punkte" cx="{_su_number(LM_CX)}" '
                  f'cy="{_su_number(LM_CY)}" r="{_su_number(LM_R_MIN_KREIS)}" '
                  f'fill="none" stroke="#FFFFFF" stroke-width="5.4" '
                  f'stroke-linecap="round" pathLength="60" '
                  f'stroke-dasharray="0.01 0.99"/>']
    # TWELVE numbers: 5, 10 … 55 **and 60 at the top**. The 60 belongs,
    # because on the photo the minute hand stood exactly on 12 and hid the
    # Stelle verdeckte.
    for i in range(1, 13):
        a = math.radians(i * 30)
        x = LM_CX + LM_R_MIN_NUMBER * math.sin(a)
        y = LM_CY - LM_R_MIN_NUMBER * math.cos(a)
        dial_parts.append(
            f'<g class="lm-minzahl" '
            f'transform="translate({_su_number(x)} {_su_number(y)})">'
            f'{_lm_number(str(i * 5), 13.0, "#8C2250", dicke=12.5)}</g>')
    dial_parts.append('</g>')
    parts.extend(dial_parts)
    # --- Stundenzeiger (dunkelrot, kurz), darunter
    parts.append(
        f'<g class="lm-std" data-lm-griff="std" '
        f'transform="rotate({stda:.2f} {_su_number(LM_CX)} {_su_number(LM_CY)})">'
        f'<rect x="{_su_number(LM_CX - LM_STD_W / 2)}" '
        f'y="{_su_number(LM_CY - LM_STD_LEN)}" width="{_su_number(LM_STD_W)}" '
        f'height="{_su_number(LM_STD_LEN + 22)}" '
        f'rx="{_su_number(LM_STD_W / 2)}" fill="url(#lm_std_{uid})"/>'
        f'<circle cx="{_su_number(LM_CX)}" cy="{_su_number(LM_CY - LM_STD_LEN + 20)}" '
        f'r="{_su_number(LM_STD_KOPF)}" fill="url(#lm_std_{uid})"/>'
        f'<line x1="{_su_number(LM_CX)}" y1="{_su_number(LM_CY + 10)}" '
        f'x2="{_su_number(LM_CX)}" y2="{_su_number(LM_CY - LM_STD_LEN - 6)}" '
        f'stroke="#000000" stroke-opacity="0" stroke-width="34" '
        f'pointer-events="stroke"/></g>')
    # --- minute hand (orange, long), above it
    parts.append(
        f'<g class="lm-min" data-lm-griff="min" '
        f'transform="rotate({mina:.2f} {_su_number(LM_CX)} {_su_number(LM_CY)})">'
        f'<rect x="{_su_number(LM_CX - LM_MIN_W / 2)}" '
        f'y="{_su_number(LM_CY - LM_MIN_LEN)}" width="{_su_number(LM_MIN_W)}" '
        f'height="{_su_number(LM_MIN_LEN + 24)}" '
        f'rx="{_su_number(LM_MIN_W / 2)}" fill="url(#lm_min_{uid})"/>'
        f'<circle cx="{_su_number(LM_CX)}" cy="{_su_number(LM_CY - LM_MIN_LEN + 36)}" '
        f'r="{_su_number(LM_MIN_KOPF)}" fill="url(#lm_min_{uid})"/>'
        f'<line x1="{_su_number(LM_CX)}" y1="{_su_number(LM_CY + 12)}" '
        f'x2="{_su_number(LM_CX)}" y2="{_su_number(LM_CY - LM_MIN_LEN - 4)}" '
        f'stroke="#000000" stroke-opacity="0" stroke-width="34" '
        f'pointer-events="stroke"/>'
        f'<circle class="lm-nabe" cx="{_su_number(LM_CX)}" cy="{_su_number(LM_CY)}" '
        f'r="{_su_number(LM_NABE)}" fill="#FBFBF7" stroke="#D9CFA2" '
        f'stroke-width="1.2"/></g>')
    # --- digits of the number discs (above the hands, see above)
    parts.extend(numbers)
    # --- button bottom right
    parts.append(_lm_button(uid, dial))
    parts.append('</g>')                    # scale wrapper
    parts.append('</g>')
    return parts


# ================================================ dice cup (Dice.swf)
# Reproduction of `Dice.swf` (one sample page 8 + `a sample file`) --
# drawn INDEPENDENTLY, without Flash and without a template file.
#
# STAGE: SWF-RECT 11100 x 10000 twips = 555 x 500 px = exactly the widget
# box (Left 234.5 / Top 38) -> 1:1 box units, no conversion.
#
# ZUSTAND (base64 in <State>):
# <data><dice version="1.1" die1="4" die2="6" die3="2" die4="5"
# numDice="2" animation="0" diceType="0" showSetup="false"/></data>
# die1..die4 = the DICE VALUES of the four possible dice (only the
# ersten `numDice` liegen), `numDice` = Anzahl (1..4).
#
# `diceType` -- PROVEN on `a sample file` (8 dice, all four
# kinds) and on the screenshot next to it. The order is NOT that of the
# Dialogliste:
# 0 = number die 6 faces, green ring
# 1 = fractions, blue ring
# 2 = Mathematische Symbole violetter Ring
# 3 = number die 10 faces, orange ring
# evidence: value 9 only occurs with diceType=3 (a d6 cannot show 9),
# diceType=1 shows 1/6 and 1/2, diceType=2 shows + x ÷.
#
# `animation` -- 0 in all dice from one sample, 1 on one die of the
# collection. The attribute only exists in the dice state, nowhere else in
# the format; general object animations are separate nodes
# (VibrateAnimation, FollowPathAnimation, BounceAnimation, RotateAnimation,
# all implemented in the converter). What `animation` switches in the original
# is NOT proven by that -- it is read and passed on as `data-anim`,
# the throw animation always runs.
# `showSetup="true"` means: the dialog was open when saving (in the
# collection once) -- it is read, but not as a start state
# taken over.
#
# OPERATION: a click on the cup rolls ALL
# lying dice anew (briefly animated, then the random result); `+` adds
# a die, `-` removes one (1..4); the gear opens
# "dice settings" (type, OK/cancel).
#
# DIMENSIONS (screenshots, 2.32 px per unit, cup outside 1160 px): ring 250 -
# silver band 240.5..229 - dark inner field 207 - die edge 122 (282 px) -
# pip r 13 (61 px), spacing 24.8 - buttons r 30 at 280 from the centre
# (+14.0 degrees, -30.4 degrees, gear 46.9 degrees).
DI_W, DI_H = 555.0, 500.0
DI_CX, DI_CY = 272.0, 250.0
DI_R = 250.0                            # Becher aussen (farbiger Ring)
DI_R_SILBER_A = 240.5                   # Silberband aussen
DI_R_SILBER_I = 229.0                   # Silberband innen
DI_R_KUGE = 207.0                       # dunkles Innenfeld
DI_EDGE = 122.0                        # Kantenlaenge eines Wuerfels
DI_PIP_R = 13.0                         # Radius eines Auges
DI_PIP_A = 24.8                         # spacing of the pips from the centre
DI_DEPTH = 6.0                          # thickness of the side edge (3D effect)
DI_BUTTONS = ((544.0, 318.0, 'plus'), (514.0, 392.0, 'minus'),
              (464.0, 455.0, 'gear'))
DI_BUTTON_R = 30.0
DI_GAST_R = 280.0                       # button distance from the cup centre
# position table per count (cup centre = 272/250). Read off the screenshots
# of one sample and the collection; the two sources scatter by ~25 units
# because Easiteach re-places the dice on a throw (the position is NOT in the
# state -- the same file always shows the same position, two different
# files with the same count differ). So: fixed slots as the
# basis, +-12 units of jitter per throw and a new rotation.
DI_PLATZ = {1: ((300.0, 300.0),),
            2: ((330.0, 148.0), (143.0, 274.0)),
            3: ((159.0, 199.0), (375.0, 183.0), (299.0, 356.0)),
            4: ((150.0, 190.0), (318.0, 190.0), (178.0, 348.0),
                (358.0, 352.0))}
DI_DREH = (17.0, 26.0, 37.0, 12.0)      # start rotation (read off the photos)
DI_JITTER = 12.0                        # scatter per throw
# index = `diceType` (see above).
DI_TYPEN = ('zahlen6', 'brueche', 'symbole', 'zahlen10')
# order in the dialog -- as it stands in the original (screenshot).
DI_DIALOG = (('zahlen6', 'Zahlenw\\u00f6rfel (6 Seiten)'),
             ('zahlen10', 'Zahlenw\\u00f6rfel (10 Seiten)'),
             ('brueche', 'Br\\u00fcche W\\u00f6rfel'),
             ('symbole', 'Mathematische Symbole'))
# face colour of the dice (from the screenshots of the four settings).
DI_COLORS = {'zahlen6': ('#E4F0B4', '#B2D055', '#7FAE33'),
             'brueche': ('#9CCEFA', '#3C90F0', '#1F63B8'),
             'symbole': ('#C4AEEF', '#9B7AE0', '#6B47B5'),
             'zahlen10': ('#F5A57F', '#E2593A', '#B93A20')}
# side edge (3D) per kind -- it was green for all at first and coloured the
# blue/violet/orange dice wrongly (seen in the comparison image).
DI_PAGE = {'zahlen6': ('#7FAE33', '#5A8624'),
            'brueche': ('#2A6FC0', '#1B4F8C'),
            'symbole': ('#6B47B5', '#4A2E85'),
            'zahlen10': ('#C64A20', '#8C3A18')}
# ring: the cup carries the colour of its kind (green/blue/violet/orange).
# Three steps (light - medium - dark) as with the measured green ring.
DI_RING = {'zahlen6': ('#DCEBB4', '#BCD77A', '#98B93C'),
           'brueche': ('#DCE9F9', '#A6C7EA', '#5E8CBE'),
           'symbole': ('#E1D8F7', '#B49CE8', '#7C59C4'),
           'zahlen10': ('#FCDCC7', '#EFA87F', '#CB6E36')}
# inner wall (207..229), darker inwards -- colours per kind from the
# green cup measured (r225 light, r217 medium, r213 dark) and tinted for the
# other kinds in the same ratio.
DI_WAND = {'zahlen6': ('#CFDC6A', '#8D9938', '#53582F', '#3A3E28'),
           'brueche': ('#9BC3E9', '#4A6E9E', '#33415A', '#2A3242'),
           'symbole': ('#BCA6EA', '#6A4FA0', '#42355C', '#312A44'),
           'zahlen10': ('#F2B183', '#A85F35', '#5E3A2A', '#3E2A22')}
# pip positions PER VALUE -- seven fixed slots in a 3x3-
# grid with 24.8 spacing; on the six (three rows) the pips touched
# thereby: on the six the dots touched -- diameter 26 at spacing 24.8,
# so the six uses the measured row spacing 35.
# measured row spacing 35 (in the original 82 px = 35 E), the other values
# stay at the measured 24.8.
DI_PIP_B = 35.0                         # row spacing of the 6
DI_AUGEN_POS = {
    1: ((0.0, 0.0),),
    2: ((-24.8, -24.8), (24.8, 24.8)),
    3: ((-24.8, -24.8), (0.0, 0.0), (24.8, 24.8)),
    4: ((-24.8, -24.8), (24.8, -24.8), (-24.8, 24.8), (24.8, 24.8)),
    5: ((-24.8, -24.8), (24.8, -24.8), (0.0, 0.0), (-24.8, 24.8),
        (24.8, 24.8)),
    6: ((-24.8, -DI_PIP_B), (24.8, -DI_PIP_B), (-24.8, 0.0), (24.8, 0.0),
        (-24.8, DI_PIP_B), (24.8, DI_PIP_B)),
}
# Rechenzeichen je Sprachraum, Index = gespeicherter Wert (0..3, Wert 4
# falls back to 0). Proven is value 1 = "x": in the collection there are
# two dice with value 1 and they show two x. Which of the two remaining
# values is ÷ and which is + CANNOT be decided from the file
# (both readings give the same set) -- set: 2 = ÷, 3 = +.
# German writes times with a middle dot and divided with a colon; fr/es
# take x and colon; everything else (unknown languages too) English.
DI_SIGN = {'de': ('−', '·', ':', '+'),
              'en': ('−', '×', '÷', '+'),
              'fr': ('−', '×', ':', '+'),
              'es': ('−', '×', ':', '+')}


def _di_plaetze():
    """The position table of all four counts as a string: groups separated by
    ";", dice by "|", each die "x,y". The JavaScript uses it to put every die
    on its slot after a count change -- without this table, switching from 2 to
    4 left two dice on the 2-slot and overlapping (noticed in the image)."""
    return ';'.join('|'.join(f'{_su_number(x)},{_su_number(y)}'
                             for x, y in DI_PLATZ[k]) for k in (1, 2, 3, 4))


def _di_sign(name):
    return ';'.join(DI_SIGN[name])


def _di_value(typ, raw):
    """Display value of a die for a kind -- the stored value is brought onto the
    value range of the kind."""
    if typ in ('zahlen6', 'brueche'):
        return max(1, min(6, raw if raw else 1))
    if typ == 'zahlen10':
        return raw % 10
    return raw % 4


def _di_auge(x, y, an):
    """One pip of the dice face (white dot)."""
    return (f'<circle class="di-auge" cx="{_su_number(x)}" '
            f'cy="{_su_number(y)}" r="{_su_number(DI_PIP_R)}" fill="#FFFFFF"'
            + ('' if an else ' style="display:none"') + '/>')


def _di_thread(r, zaehne=16):
    """Gear silhouette (same build as with the clock)."""
    points = []
    for i in range(zaehne):
        a = math.radians(i * 360.0 / zaehne)
        rr = r if (i % 2 == 0) else r * 0.78
        points.append(f'{_su_number(rr * math.sin(a))},'
                      f'{_su_number(-rr * math.cos(a))}')
    return 'M' + ' L'.join(points) + ' Z'


def _di_button(x, y, kind):
    """One of the three buttons on the cup: + (more dice), - (fewer), gear
    (settings). In the original the minus is a light key capsule with a dark
    bar (traced at zoom), not a plain bar."""
    r = DI_BUTTON_R
    if kind == 'plus':
        icon = ('<path d="M-11,0 L11,0 M0,-11 L0,11" stroke="#E8EAF0" '
                'stroke-width="5" stroke-linecap="round"/>')
        title, key = 'W\\u00fcrfel hinzuf\\u00fcgen', 'di_mehr'
    elif kind == 'minus':
        # grey bar directly in the dark circle, not an oval with a dark
        # bar inside.
        icon = ('<path d="M-12,0 L12,0" stroke="#B9BFC9" stroke-width="6" '
                'stroke-linecap="round"/>')
        title, key = 'W\\u00fcrfel entfernen', 'di_weniger'
    else:
        icon = (f'<path d="{_di_thread(r * 0.74)}" fill="#C9CFD8" '
                f'fill-rule="evenodd"/>'
                f'<circle r="{_su_number(r * 0.26)}" fill="#2E2C36"/>')
        title, key = 'W\\u00fcrfeleinstellungen', 'di_einst'
    return (f'<g class="di-knopf" data-di-cmd="{kind}" tabindex="0" '
            f'role="button" transform="translate({_su_number(x)} '
            f'{_su_number(y)})">'
            f'<title data-i18n="{key}">{title}</title>'
            f'<circle r="{_su_number(r)}" fill="#2E2C36" stroke="#8F96A2" '
            f'stroke-width="1.4"/>'
            f'<circle r="{_su_number(r - 3.5)}" fill="none" stroke="#000000" '
            f'stroke-opacity="0.35" stroke-width="1.6"/>{icon}</g>')


def _di_area(uid, nr, typ, value, x, y, dreh, view):
    """One dice face: body plus the contents of ALL four kinds.

    The four contents stand in the SVG at the same time and are shown/hidden
    (`.di-pips`, `.di-zahl`, `.di-bruch`, `.di-sym`); the JavaScript switches
    the same elements on a throw and on a type change. This way the geometry
    stays in the converter, the script only changes visibility and text."""
    k = DI_EDGE / 2.0
    an = {t: ('' if typ == t else ' style="display:none"') for t in DI_TYPEN}
    w6 = _di_value('zahlen6', value if value else 1)
    lagen = DI_AUGEN_POS[w6]
    pips = ''.join(_di_auge(ax, ay, i < len(lagen))
                   for i, (ax, ay) in enumerate(lagen))
    # Six pip slots always exist in the SVG (JavaScript sets position and
    # visibility on a throw); missing ones are appended invisible.
    pips += ''.join(_di_auge(0.0, 0.0, False)
                    for _ in range(6 - len(lagen)))
    number10 = _di_value('zahlen10', value)
    bruch = _di_value('brueche', value if value else 1)
    sym = DI_SIGN['de'][_di_value('symbole', value)]
    tf = (f'translate({_su_number(x)} {_su_number(y)}) rotate({_su_number(dreh)})')
    poly_an = '' if typ == 'zahlen10' else ' style="display:none"'
    koerper_an = ' style="display:none"' if typ == 'zahlen10' else ''
    return ''.join((
        f'<g class="di-w" data-nr="{nr}" data-wert="{value}" '
        f'data-x0="{_su_number(x)}" data-y0="{_su_number(y)}" '
        f'data-dreh="{_su_number(dreh)}" transform="{tf}"'
        + ('' if view else ' style="display:none"') + '>',
        # drop shadow and side edge: in the original the die is a
        # thick body (dark edge bottom right), not a flat square.
        f'<ellipse cx="{_su_number(3)}" cy="{_su_number(8)}" '
        f'r="{_su_number(k * 0.92)}" fill="#000000" opacity="0.10"/>',
        f'<rect class="di-seite" x="{_su_number(-k + DI_DEPTH)}" '
        f'y="{_su_number(-k + DI_DEPTH + 3)}" width="{_su_number(DI_EDGE)}" '
        f'height="{_su_number(DI_EDGE)}" rx="17" '
        f'fill="url(#di_seite_{typ}_{uid})"{poly_an}/>',
        f'<rect class="di-koerper" x="{_su_number(-k)}" y="{_su_number(-k)}" '
        f'width="{_su_number(DI_EDGE)}" height="{_su_number(DI_EDGE)}" '
        f'rx="17" fill="url(#di_{typ}_{uid})" stroke="#4A4A56" '
        f'stroke-opacity="0.25" stroke-width="1"{koerper_an}/>',
        # The body of the ten-sider is built in the BROWSER (diPolyZeichnen):
        # a pentagonal trapezohedron with ten kite faces, whose
        # face numbers depend on the value -- so the geometry sits in
        # ONE place (JavaScript) and need not be maintained twice.
        f'<g class="di-poly"{poly_an}/>',
        f'<g class="di-pips"{an["zahlen6"]}>{pips}</g>',
        f'<text class="di-zahl"{an["zahlen10"]} x="0" y="0" '
        f'text-anchor="middle" dominant-baseline="central" '
        f'font-family="Arial,Helvetica,sans-serif" font-size="62" '
        f'font-weight="700" fill="#FFFFFF">{number10}</text>',
        f'<g class="di-bruch"{an["brueche"]}>'
        f'<text class="di-bz" x="0" y="-24" text-anchor="middle" '
        f'dominant-baseline="central" font-family="Arial,Helvetica,'
        f'sans-serif" font-size="40" font-weight="700" '
        f'fill="#FFFFFF">1</text>'
        f'<rect x="-22" y="-2.5" width="44" height="5" rx="2.5" '
        f'fill="#FFFFFF"/>'
        f'<text class="di-bn" x="0" y="25" text-anchor="middle" '
        f'dominant-baseline="central" font-family="Arial,Helvetica,'
        f'sans-serif" font-size="40" font-weight="700" '
        f'fill="#FFFFFF">{bruch}</text></g>',
        f'<g class="di-sym"{an["symbole"]}>'
        f'<text class="di-symt" x="0" y="0" text-anchor="middle" '
        f'dominant-baseline="central" font-family="Arial,Helvetica,'
        f'sans-serif" font-size="72" font-weight="700" fill="#FFFFFF"'
        f'>{esc(sym)}</text>'
        # middle dot and colon as DOTS: as font they are barely visible on the
        # dice face (Arial sets them tiny).
        f'<circle class="di-pk" data-pk="1" cx="0" cy="-15" '
        f'r="12" fill="#FFFFFF" style="display:none"/>'
        f'<circle class="di-pk" data-pk="2" cx="0" cy="15" '
        f'r="12" fill="#FFFFFF" style="display:none"/></g>',
        '</g>'))


def _di_dialog(uid, typ):
    """Dialog "dice settings": four dice kinds with preview.

    Preview as HTML/CSS, NOT as its own <svg>: an inline SVG inside the
    foreignObject cuts the file for test_werkzeug_bedienung (the same trap as
    with the clock). The order of the rows is that of the original -- it is NOT
    the order of the `diceType` values, therefore every radio button carries
    the type name as its value."""
    w0, h0 = 470.0, 300.0
    x0, y0 = (DI_W - w0) / 2.0, 100.0
    rows = ''.join(
        f'<label class="di-zeile"><span data-i18n="di_{t}">{esc(de)}</span>'
        f'<input type="radio" name="di_typ_{uid}" '
        f'data-di-typ="{DI_TYPEN.index(t)}"'
        + (' checked="checked"' if t == typ else '') + '/></label>'
        for t, de in DI_DIALOG)
    return (
        f'<foreignObject class="di-dlgwrap" x="{_su_number(x0)}" '
        f'y="{_su_number(y0)}" width="{_su_number(w0)}" '
        f'height="{_su_number(h0)}" style="display:none">'
        f'<div xmlns="http://www.w3.org/1999/xhtml" class="su-dlg di-dlg" '
        f'data-di-dlg="settings" style="--s:1">'
        f'<div class="su-dlgtitel" data-i18n="di_title">'
        f'W\\u00fcrfeleinstellungen</div>'
        f'<div class="su-dlgbody di-body">'
        f'<div class="di-links">'
        f'<div class="su-hinweis" data-i18n="di_type">W\\u00fcrfeltyp</div>'
        f'{rows}</div>'
        f'<div class="di-rechts"><div class="di-pv" data-typ="{typ}">'
        f'<div class="di-pv-w"><i class="di-pv-a"></i>'
        f'<span class="di-pv-t">1</span>'
        f'<span class="di-pv-b"><b>1</b><i></i><em>1</em></span>'
        f'<span class="di-pv-s">+</span></div></div></div>'
        f'</div>'
        f'<div class="su-fuss">'
        f'<button type="button" class="su-knopf su-ok" data-di-cmd="ok" '
        f'data-i18n="su_ok">OK</button>'
        f'<button type="button" class="su-knopf" data-di-cmd="cancel" '
        f'data-i18n="su_cancel">Abbrechen</button>'
        f'</div></div></div></foreignObject>')


def _dice(o, di):
    """Dice cup reproduction (Dice.swf): cup with 1..4 dice.

    The stored state provides kind (`diceType`), count (`numDice`) and the four
    dice values (`die1`..`die4`, see comment above). The rolling happens in the
    browser; the file shows its stored state on opening."""
    attr = dict(di.attrib) if di is not None else {}

    def whole(name, default, lo, hi):
        try:
            v = int(round(float(str(attr.get(name)).replace(',', '.'))))
        except (TypeError, ValueError):
            v = default
        return max(lo, min(hi, v))

    n = whole('numDice', 1, 1, 4)
    typ = DI_TYPEN[whole('diceType', 0, 0, 3)]
    anim = whole('animation', 0, 0, 1)
    raw = [whole(f'die{i}', i, 0, 99) for i in (1, 2, 3, 4)]
    uid = (o.el.get('Id') or 'di').replace('-', '')[:10]
    s = min(o.w / DI_W, o.h / DI_H)         # KeepAspectRatio: gleiche Skala
    dx = (o.w - DI_W * s) / 2.0
    dy = (o.h - DI_H * s) / 2.0
    o.report['dice'] = o.report.get('dice', 0) + 1
    o.report['dice_type'] = typ
    o.report['dice_count'] = n
    defs = ['<defs>']
    for t in DI_TYPEN:
        hell, mittel, dunkel = DI_COLORS[t]
        defs.append(
            f'<radialGradient id="di_{t}_{uid}" cx="0.32" cy="0.24" '
            f'r="0.92"><stop offset="0" stop-color="{hell}"/>'
            f'<stop offset="0.62" stop-color="{mittel}"/>'
            f'<stop offset="1" stop-color="{dunkel}"/></radialGradient>')
        f'<linearGradient id="di_seite_{t}_{uid}" x1="0" y1="0" x2="0.4" '
        f'y2="1"><stop offset="0" stop-color="{DI_PAGE[t][0]}"/>'
        f'<stop offset="1" stop-color="{DI_PAGE[t][1]}"/></linearGradient>'
        rh, rm, rd = DI_RING[t]
        defs.append(
            f'<radialGradient id="di_ring_{t}_{uid}" cx="0.36" cy="0.18" '
            f'r="0.95"><stop offset="0" stop-color="{rh}"/>'
            f'<stop offset="0.5" stop-color="{rm}"/>'
            f'<stop offset="1" stop-color="{rd}"/></radialGradient>')
        wh, wm, wd, wdd = DI_WAND[t]
        defs.append(
            f'<radialGradient id="di_innen_{t}_{uid}" '
            f'gradientUnits="userSpaceOnUse" cx="{_su_number(DI_CX)}" '
            f'cy="{_su_number(DI_CY)}" r="229">'
            f'<stop offset="0.912" stop-color="{wdd}"/>'
            f'<stop offset="0.938" stop-color="{wd}"/>'
            f'<stop offset="0.965" stop-color="{wm}"/>'
            f'<stop offset="0.982" stop-color="{wh}"/>'
            f'<stop offset="1" stop-color="{wh}"/></radialGradient>')
    defs.append(
        # silver: light top left, dark bottom right (as in the photo)
        f'<linearGradient id="di_silber_{uid}" x1="0.1" y1="0" x2="0.9" '
        f'y2="1"><stop offset="0" stop-color="#DDE3EC"/>'
        f'<stop offset="0.4" stop-color="#B2BAC9"/>'
        f'<stop offset="0.75" stop-color="#CDD4E0"/>'
        f'<stop offset="1" stop-color="#E6EBF3"/></linearGradient>'
        f'<radialGradient id="di_kuge_{uid}" cx="0.44" cy="0.34" r="0.9">'
        f'<stop offset="0" stop-color="#312E39"/>'
        f'<stop offset="0.7" stop-color="#2D2A34"/>'
        f'<stop offset="1" stop-color="#26242C"/></radialGradient>'
        # polyhedron of the ten-sider (orange, from the screenshot of the kind)
        f'<radialGradient id="di_poly_{uid}" cx="0.34" cy="0.24" r="0.9">'
        f'<stop offset="0" stop-color="#F5A57F"/>'
        f'<stop offset="0.6" stop-color="#E2593A"/>'
        f'<stop offset="1" stop-color="#B93A20"/></radialGradient>')
    defs.append(f'<clipPath id="di_clip_{uid}"><circle cx="{_su_number(DI_CX)}" '
                f'cy="{_su_number(DI_CY)}" '
                f'r="{_su_number(DI_R_KUGE)}"/></clipPath></defs>')
    parts = [f'<g class="di" data-di="1" data-wuerfel="1" data-uid="{uid}" '
             f'data-typ="{typ}" data-n="{n}" data-anim="{anim}" '
             f'data-w1="{raw[0]}" data-w2="{raw[1]}" '
             f'data-w3="{raw[2]}" data-w4="{raw[3]}" '
             f'data-plaetze="{_di_plaetze()}" '
             f'data-zeichen-de="{esc(_di_sign("de"))}" '
             f'data-zeichen-en="{esc(_di_sign("en"))}" '
             f'data-zeichen-fr="{esc(_di_sign("fr"))}" '
             f'data-zeichen-es="{esc(_di_sign("es"))}">',
             ''.join(defs),
             f'<g transform="translate({_su_number(dx)} {_su_number(dy)}) '
             f'scale({s:.5f})">']
    # --- wing plate on the ring: the silver sheet on which the three buttons
    # sit. Drawn as a thick arc with round caps (stroke-linecap),
    # so the capsule shape works without path maths. Measured outer edge
    # 329; the arc runs from 4 to 58 degrees, the caps to -6 and 68.
    rm = (240.0 + 322.0) / 2.0
    width = 322.0 - 240.0
    a1, a2 = math.radians(4.0), math.radians(58.0)
    px1, py1 = DI_CX + rm * math.cos(a1), DI_CY + rm * math.sin(a1)
    px2, py2 = DI_CX + rm * math.cos(a2), DI_CY + rm * math.sin(a2)
    parts.append(
        f'<path class="di-fluegel" d="M{_su_number(px1)},{_su_number(py1)} '
        f'A{_su_number(rm)},{_su_number(rm)} 0 0 1 {_su_number(px2)},'
        f'{_su_number(py2)}" fill="none" '
        f'stroke="url(#di_silber_{uid})" '
        f'stroke-width="{_su_number(width)}" stroke-linecap="round"/>')
    # --- cup: coloured ring of the kind, silver band, dark inner field
    parts.append(
        f'<circle cx="{_su_number(DI_CX)}" cy="{_su_number(DI_CY + 7)}" '
        f'r="{_su_number(DI_R)}" fill="#000000" opacity="0.07"/>')
    parts.append(
        f'<circle class="di-ring" cx="{_su_number(DI_CX)}" '
        f'cy="{_su_number(DI_CY)}" r="{_su_number(DI_R)}" '
        f'fill="url(#di_ring_{typ}_{uid})" stroke="#6E7A6A" '
        f'stroke-width="2"/>')
    parts.append(
        f'<circle cx="{_su_number(DI_CX)}" cy="{_su_number(DI_CY)}" '
        f'r="{_su_number((DI_R_SILBER_A + DI_R_SILBER_I) / 2.0)}" '
        f'fill="none" stroke="url(#di_silber_{uid})" '
        f'stroke-width="{_su_number(DI_R_SILBER_A - DI_R_SILBER_I)}"/>')
    parts.append(
        f'<circle class="di-innen" cx="{_su_number(DI_CX)}" '
        f'cy="{_su_number(DI_CY)}" r="{_su_number(DI_R_SILBER_I)}" '
        f'fill="url(#di_innen_{typ}_{uid})"/>')
    parts.append(
        f'<circle class="di-kuge" cx="{_su_number(DI_CX)}" '
        f'cy="{_su_number(DI_CY)}" r="{_su_number(DI_R_KUGE)}" '
        f'fill="url(#di_kuge_{uid})" stroke="#59566A" '
        f'stroke-width="1.6"/>')
    # --- dice: clipped to the inner field so none lies on the ring
    parts.append(f'<g class="di-flaeche" clip-path="url(#di_clip_{uid})">')
    for i in range(4):
        x, y = DI_PLATZ[n][i] if i < n else DI_PLATZ[4][i]
        parts.append(_di_area(uid, i + 1, typ, raw[i], x, y,
                                 DI_DREH[i], i < n))
    parts.append('</g>')
    # --- buttons
    for x, y, kind in DI_BUTTONS:
        parts.append(_di_button(x, y, kind))
    parts.append(_di_dialog(uid, typ))
    parts.append('</g>')                    # scaling
    parts.append('</g>')
    return parts


# ============================== Zufallsgenerator (randomItem)
# Reproduction of the Flash module from `one sample.etng` p. 10 (`Literacy.swf`) and p. 11
# (`Mathematics.swf`) -- ONE module, two faces.
#
# Evidence for "one module": both SWFs have the same stage (SWF-RECT
# 26991 x 14560 twips = 1349,55 x 728,0 px), dieselbe Unterstruktur
# (assets/ locale/ rsls/), the same VersionInfo and -- decisively --
# the SAME state format. They differ only by content and
# colour, and both are in the data (`Menu_*.xml`:
# `<settings contentStyleName="orangeContent"/>`).
#
# ZUSTAND (base64 in <State>):
# <data><randomItem version="1.1">
# <game numItems="5" numColumns="1" changesMade="true" editing="false">
# <columns>
# <column currentIndex="0" editing="false">
# <item type="Text">Wort</item> (numItems Stueck)
# </column> (numColumns Stueck)
# </columns>
# </game>
# </randomItem></data>
#
# Measured on 27 widgets (one sample p.10/11 + a sample file p.1/2):
# * `numItems` = rows PER column; all columns equally long, empty cells
# are <item type="Text"/> without text
# * `numColumns` = Spalten (belegt: 1, 2, 3, 4, 5, 8)
# * `currentIndex` PER COLUMN = the displayed row. Evidence: a sample file p.1
#     W10 has 0 and 1 -> the screenshot shows "Hass | Rache";
# p.2 W14 (0/1/0) shows "0 1 1" = the hand-built binary generator.
# consequence: the columns pull INDEPENDENTLY -- nothing is dragged along and
# nothing is computed, "=" is a text item like any other.
# * `changesMade` = own generator (true) vs. lesson (false)
# * `editing` = settings dialog was open when saving
# * `randomItem` WITHOUT `<game>` = library never opened (5 of 25
# widgets in a sample file)
#
# LESSONS: `<Source>` in the <Widget> names the library (GUID). There they lie
# as PLAIN XML: resources/<GUID>/data/<language>/Game_*.xml, plus
# Menu_*.xml (order + colour) and assets/GameIcon_*.swf. They are
# shipped along -- but ONLY if the file brings them; a standalone
# published widget has no lessons (copyright) and then offers
# only its own generator. That is no special case in the original: there are
# widgets with an empty state.
#
# DIMENSIONS: Easiteach stretches the box to 4.104:1 (all 27 widgets measured),
# so the stage is NOT shown 1:1. Shares of the box height, of the
# measured (instance 889 x 211 px): border top 5.2 %, field
# 5.2..54.2 %, band "rotate" 54.2..77.0 %, footer 77.5..100 %.
ZF_W, ZF_H = 888.0, 216.0               # reference size (ratio 4.111)
ZF_BORDER = 11.0
ZF_FIELD_TOP, ZF_FIELD_H = 11.0, 106.0
ZF_BAND_H = 49.0                        # band with the "rotate" button
ZF_FUSS_TOP = 167.0
ZF_BUTTON_W, ZF_BUTTON_H = 96.0, 26.0
ZF_FUSS_COLOR = '#1A1A2E'
ZF_STIL = {
    'orange': {'flaeche': '#C4601C', 'licht': '#DD8A44', 'kante': '#8A3C0C',
               'knopf': '#DC8B45', 'knopfkante': '#9A4712',
               'feldkante': '#C9BDB2'},
    'blue': {'flaeche': '#1A56A8', 'licht': '#5A8ED8', 'kante': '#0E3468',
             'knopf': '#4A82CE', 'knopfkante': '#123A72',
             'feldkante': '#B6C2D2'},
}
# language table for the CONTENT: the lesson files are stored as folders
# `<code>_<COUNTRY>` in the .etng (40 of them). The browser reports e.g. "de-DE",
# "it-IT", "pt-BR". First the full folder, then the language, then English.
ZF_BIB = {}                             # guid -> {'stil':…, 'sprachen':…}
ZF_ZIP = None                           # set in convert


def _zf_dekod(b):
    """Lesson files: UTF-16 (with BOM), UTF-8 -- and WINDOWS-1252.

    Cause: `Game_StartsEnds.xml` (de_DE) is **Windows-1252** -- the umlauts are
    a SINGLE byte there (0xE4 = "ä"). Read as UTF-8 that became U+FFFD
    (replacement character), which showed up as a box with a question mark.
    Now: strict UTF-8, otherwise cp1252."""
    if b[:2] in (b'\xff\xfe', b'\xfe\xff'):
        return b.decode('utf-16')
    if b[:3] == b'\xef\xbb\xbf':
        return b[3:].decode('utf-8', 'replace')
    try:
        return b.decode('utf-8')
    except UnicodeDecodeError:
        return b.decode('cp1252', 'replace')


def _zf_library(guid):
    """Read the lessons of a library (cached, once per file).

    Return: {'stil': 'orange'|'blue',
                'sprachen': {'de': [[name, [column…], 'text'|'numbers'], …]}}
    Order = order in `Menu_*.xml` (that is how it stands in the original)."""
    if not guid:
        return {'stil': 'orange', 'sprachen': {}}
    if guid in ZF_BIB:
        return ZF_BIB[guid]
    bib = {'stil': 'orange', 'sprachen': {}}
    if ZF_ZIP is not None:
        namen = [n for n in ZF_ZIP.namelist()
                 if n.startswith('resources/%s/data/' % guid)]
        order = []
        for n in namen:
            if '/Menu_' not in n:
                continue
            try:
                txt = _zf_dekod(ZF_ZIP.read(n))
            except Exception:
                continue
            m = re.search(r'contentStyleName="(\w+?)Content"', txt)
            if m and m.group(1) in ZF_STIL:
                bib['stil'] = m.group(1)
            order = [m.group(1) for m in
                       re.finditer(r'dataFileName="([^"]+)"', txt)]
            break
        raw = []
        for n in namen:
            if '/Game_' not in n or not n.endswith('.xml'):
                continue
            parts = n.split('/')
            if len(parts) < 5:
                continue
            full, datei = parts[3], parts[4]
            # key = FULL folder name (`de_DE`, `en_GB`, `en_US`, ...).
            # Keying on the language alone produced duplicate lessons: `en`
            # collected en_GB AND en_US (16 instead of 8 lessons, each
            # twice) -- noticed in the test.
            spr = full
            try:
                r = ET.fromstring(_zf_dekod(ZF_ZIP.read(n)))
            except Exception:
                continue        # broken file: lesson skipped, no abort
            g = r.find('game')
            if g is None:
                continue
            columns = ['\u001f'.join((it.text or '') for it in c.findall('item'))
                       for c in r.iter('column')]
            kind = 'zahlen' if 'Number' in (g.get('thumbnailPath') or '') else 'text'
            raw.append((spr, datei, [g.get('name') or '', columns, kind]))
        rang = {d: i for i, d in enumerate(order)}
        for spr in sorted({r[0] for r in raw}):
            own = [r for r in raw if r[0] == spr]
            own.sort(key=lambda r: rang.get(r[1], 999))
            bib['sprachen'][spr] = [r[2] for r in own]
    ZF_BIB[guid] = bib
    return bib


def _zf_attr(s):
    """JSON into an attribute -- only the three characters that break one."""
    return (s.replace('&', '&amp;').replace('"', '&quot;')
            .replace('<', '&lt;'))


def _zf_columns_svg(uid, columns, idx, stil, edit):
    """Fields + "rotate" buttons (the JavaScript rebuilds them on every turn)."""
    color = ZF_STIL.get(stil, ZF_STIL['orange'])
    k = max(1, len(columns))
    gap = ZF_BORDER
    width = (ZF_W - 2 * ZF_BORDER - (k - 1) * gap) / k
    out = []
    for i, sp in enumerate(columns):
        x = ZF_BORDER + i * (width + gap)
        cx = x + width / 2.0
        value = sp[idx[i]] if idx[i] < len(sp) else ''
        out.append(
            f'<g data-zf-spalte="{i}">'
            f'<rect class="zf-feld" x="{_su_number(x)}" y="{_su_number(ZF_FIELD_TOP)}" '
            f'width="{_su_number(width)}" height="{_su_number(ZF_FIELD_H)}" rx="2" '
            f'fill="#FFFFFF" stroke="{color["feldkante"]}" stroke-width="1.4"/>'
            f'<rect x="{_su_number(x + 1.4)}" y="{_su_number(ZF_FIELD_TOP + 1.4)}" '
            f'width="{_su_number(width - 2.8)}" height="{_su_number(ZF_FIELD_H * 0.34)}" '
            f'rx="2" fill="#000000" opacity="0.035"/>'
            f'<text class="zf-wort" x="{_su_number(cx)}" '
            f'y="{_su_number(ZF_FIELD_TOP + ZF_FIELD_H / 2.0)}" '
            f'text-anchor="middle" dominant-baseline="middle" '
            f'font-family="Arial,Helvetica,sans-serif" fill="#1B1B1B" '
            f'font-size="{_su_number(ZF_FIELD_H * 0.62)}">{esc(value)}</text>'
            f'<g class="zf-dreh" data-zf-dreh="{i}" tabindex="0" role="button">'
            f'<rect x="{_su_number(cx - ZF_BUTTON_W / 2)}" '
            f'y="{_su_number(ZF_FIELD_TOP + ZF_FIELD_H + (ZF_BAND_H - ZF_BUTTON_H) / 2)}" '
            f'width="{_su_number(ZF_BUTTON_W)}" height="{_su_number(ZF_BUTTON_H)}" rx="4" '
            f'fill="{color["knopf"]}" stroke="{color["knopfkante"]}" stroke-width="1"/>'
            f'<text x="{_su_number(cx)}" '
            f'y="{_su_number(ZF_FIELD_TOP + ZF_FIELD_H + ZF_BAND_H / 2 + 1)}" '
            f'text-anchor="middle" dominant-baseline="middle" '
            f'font-family="Arial,Helvetica,sans-serif" font-size="13" '
            f'fill="#FFFFFF" data-i18n="zf_drehen">Drehen</text>'
            f'</g></g>')
    return ''.join(out)


def _zf_zahnrad(cx, cy, r=6.4, zahn=2.6, zaehne=8, bohrung=2.4):
    """Gear as a path (a circle is not a gear).

    Eight teeth, four points each: foot left, head left, head right, foot
    right. The bore is placed on top in the bar colour -- that saves an evenodd
    path and is exact for a single-colour bar."""
    schritt = 2.0 * math.pi / zaehne
    parts = []
    for i in range(zaehne):
        a = i * schritt
        for angle, rad in ((-0.26 * schritt, r), (-0.13 * schritt, r + zahn),
                            (0.13 * schritt, r + zahn), (0.26 * schritt, r)):
            parts.append(f'{_su_number(cx + rad * math.cos(a + angle))},'
                         f'{_su_number(cy + rad * math.sin(a + angle))}')
    return (f'<path class="zf-zahnrad" d="M{" L".join(parts)} Z" '
            f'fill="#EDEDF2" stroke="#EDEDF2" stroke-width="1.1" '
            f'stroke-linejoin="round"/>'
            f'<circle cx="{_su_number(cx)}" cy="{_su_number(cy)}" '
            f'r="{_su_number(bohrung)}" fill="{ZF_FUSS_COLOR}"/>')


def _zf_fuss():
    """Footer of the "normal" view (static; the JS sets it per mode).

    Read off the original: "roll all columns" · "set up" with gear · "menu" ·
    checkbox "no repetition". NO "remove".

    Build-up: icon and text sit as a PAIR close together (spacing 6),
    left-aligned in the button; the buttons are built tight around their
    content so the pair looks centred. The baseline is NOT
    `dominant-baseline=central` (that centres the em box, not the ink, which is
    why the text sat visibly too low) but `alphabetic` on box centre + half cap
    height (14 x 0.716 / 2 = 5.0). In the browser zfPass() recomputes the
    baseline from the measured ink."""
    y = ZF_FUSS_TOP
    ym = y + (ZF_H - y) / 2.0
    t = ('font-family="Arial,Helvetica,sans-serif" font-size="14" fill="#EDEDF2" '
         'dominant-baseline="alphabetic"')
    hm = ZF_H - 6.0
    by, bh = y + 4.0, ZF_H - y - 8.0
    reason = ym + 5.0                        # Grundlinie (Versalmitte)

    def button(cmd, x, width, key, text, ikon=''):
        tx = x + 10.0 + (20.0 if ikon else 0.0)
        return (f'<g class="zf-taste" data-zf-cmd="{cmd}" tabindex="0" role="button">'
                f'<rect class="zf-box" x="{_su_number(x)}" y="{_su_number(by)}" '
                f'width="{_su_number(width)}" height="{_su_number(bh)}" rx="5" '
                f'fill="#FFFFFF" fill-opacity="0.10"/>'
                f'{ikon}'
                f'<text class="zf-flabel" x="{_su_number(tx)}" y="{_su_number(reason)}" '
                f'{t} data-i18n="{key}">{text}</text></g>')

    p = [f'<path class="zf-fuss" d="M0,{_su_number(y)} H{ZF_W} V{_su_number(hm)} '
         f'A6,6 0 0 1 {ZF_W - 6},{ZF_H} H6 A6,6 0 0 1 0,{_su_number(hm)} Z" '
         f'fill="{ZF_FUSS_COLOR}"/>']
    # 1) Roll all columns -- circular arrow 14x14, 6 units next to the word
    arrow = (f'<g class="zf-ikon" transform="translate(24,{_su_number(ym)})">'
             f'<path d="M-6,0 a6,6 0 1 1 1.8,4.3" fill="none" stroke="#EDEDF2" '
             f'stroke-width="1.7" stroke-linecap="round"/>'
             f'<path d="M-7.2,-4.6 l1.6,4.4 l4.4,-0.9" fill="none" stroke="#EDEDF2" '
             f'stroke-width="1.7" stroke-linecap="round"/></g>')
    p.append(button('alle', 14.0, 176.0, 'zf_alle', 'Alle Spalten drehen', arrow))
    # 2) settings -- gear on the right, also 6 units from the word
    zahn = (f'<g class="zf-ikon" data-ikon="rechts" transform="translate({_su_number(254.0 + 10.0 + 74.0)},'
            f'{_su_number(ym)})">{_zf_zahnrad(0.0, 0.0, 6.0, 2.4)}</g>')
    p.append(button('einst', 198.0, 132.0, 'zf_einr', 'Einrichten', zahn))
    # 3) Menu -- plain button, no arrow
    p.append(button('menu', 338.0, 62.0, 'zf_menu', 'Menü'))
    # 4) separator line + box
    p.append(f'<path d="M412,{_su_number(y + 10)} v{_su_number(ZF_H - y - 20)}" '
             f'stroke="#EDEDF2" stroke-width="1" opacity="0.5"/>')
    p.append(f'<g class="zf-taste" data-zf-cmd="wieder" tabindex="0" role="button">'
             f'<rect class="zf-haken" x="424" y="{_su_number(ym - 6)}" width="12" height="12" '
             f'rx="2" fill="#FFFFFF" stroke="#9A9AA8" stroke-width="1"/>'
             f'<path class="zf-hakenstrich" d="M426.5,{_su_number(ym)} l3,3.5 l6,-7" '
             f'fill="none" stroke="#1A1A2E" stroke-width="2" stroke-linecap="round" '
             f'stroke-linejoin="round" style="display:none"/>'
             f'<text x="444" y="{_su_number(reason)}" {t} data-i18n="zf_keinew">'
             f'Keine Wiederholung</text></g>')
    return ''.join(p)


def _random(o, ri):
    """Random generator reproduction (`randomItem`): word and number module in one."""
    game = ri.find('game') if ri is not None else None
    gattr = dict(game.attrib) if game is not None else {}

    def whole(name, default, lo, hi):
        try:
            v = int(round(float(str(gattr.get(name)).replace(',', '.'))))
        except (TypeError, ValueError):
            v = default
        return max(lo, min(hi, v))

    anz = whole('numItems', 5, 1, 200)
    k = whole('numColumns', 1, 1, 8)
    edit = str(gattr.get('editing', 'false')).lower() == 'true'
    columns, idx = [], []
    if game is not None:
        for col in game.findall('columns/column'):
            it = [(e.text or '') for e in col.findall('item')]
            it = (it + [''] * anz)[:anz]
            try:
                ci = int(col.get('currentIndex') or 0)
            except ValueError:
                ci = 0
            columns.append(it)
            idx.append(max(0, min(anz - 1, ci)))
    if not columns:
        columns, idx, k = [[''] * anz], [0], 1
    k = min(k, len(columns))
    columns, idx = columns[:k], idx[:k]

    guid = (o.el.findtext('Source') or '').strip()
    bib = _zf_library(guid)
    stil = bib['stil']
    color = ZF_STIL.get(stil, ZF_STIL['orange'])
    uid = (o.el.get('Id') or 'zf').replace('-', '')[:10]
    s = min(o.w / ZF_W, o.h / ZF_H)
    dx = (o.w - ZF_W * s) / 2.0
    dy = (o.h - ZF_H * s) / 2.0
    o.report['random'] = o.report.get('random', 0) + 1
    if bib['sprachen']:
        o.report['random_lessons'] = o.report.get('random_lessons', 0) + 1
    parts = [
        f'<g class="zf" data-zf="1" data-zf-bib="{esc(guid)}" '
        f'data-zf-stil="{stil}" data-zf-anz="{anz}" data-zf-spalten="{k}" '
        f'data-zf-edit="{int(edit)}" data-w="{_su_number(o.w)}" '
        f'data-h="{_su_number(o.h)}" '
        f'data-zf-daten="{_zf_attr(json.dumps(columns, ensure_ascii=False))}" '
        f'data-zf-idx="{_zf_attr(json.dumps(idx))}">',
        f'<defs><linearGradient id="zf_g_{uid}" x1="0" y1="0" x2="0" y2="1">'
        f'<stop offset="0" stop-color="{color["licht"]}"/>'
        f'<stop offset="1" stop-color="{color["flaeche"]}"/></linearGradient></defs>',
        f'<g transform="translate({_su_number(dx)},{_su_number(dy)}) scale({_su_number(s)})">',
        f'<rect class="zf-flaeche" x="0" y="0" width="{ZF_W}" height="{ZF_H}" '
        f'rx="7" fill="url(#zf_g_{uid})" stroke="{color["kante"]}" stroke-width="1.6"/>',
        f'<g data-zf-felder="">{_zf_columns_svg(uid, columns, idx, stil, edit)}</g>',
        f'<g data-zf-fuss="">{_zf_fuss()}</g>',
        '</g></g>',
    ]
    return parts


# ============================================== Matching pairs (matching_pair)
# State (base64 XML in <State>):
#   <data><matching_pair version="1" gameState="play_game|main_menu"
#     gameType="customGame|readymadeGame|" selectedGamePage="1"
#     selectedGame="3" showAnswer="false" maxPair="6">
#     <timer seconds="0" playing="false"/>
#     <game name="" thumbnail="" score="0"><pairs>…</pairs></game>
#     <user_game name=""><pairs>…</pairs></user_game>
#   </matching_pair></data>
#
# `maxPair` = pairs drawn per game: 6 for the own game (12 cards, 4x3),
# 8 for a ready-made game (16 cards, 4x4). The own pairs are the twelve
# slots of <user_game> (empty ones carry pairId="NaN"); <game> holds the
# pairs of the current draw. Ready-made games sit next to the .swf as
# `data/<language>/Game_*.xml`, order in `data/Menu_MatchingPairs.xml`.
# Layout and behaviour: see mpInit.
MP_MENU = {}                           # guid -> {language folder: [game, ...]}

MP_COLOUR = {
    'red': '#E01F1F', 'yellow': '#F5D400', 'green': '#2FA12F',
    'purple': '#8A3FBF', 'orange': '#F08A1C', 'blue': '#1F5FD0',
    'black': '#111111', 'white': '#FFFFFF', 'grey': '#9A9A9A',
    'silver': '#C2C7CC', 'gold': '#D9A81E', 'pink': '#E8609A',
    'cream': '#F2E3C2',
}

MP_SHAPE_FILL = '#CC3510'


def _mp_poly(pts):
    return ' '.join('%s,%s' % (('%.1f' % x).rstrip('0').rstrip('.'),
                               ('%.1f' % y).rstrip('0').rstrip('.'))
                    for x, y in pts)


def _mp_ngon(n, r, cx=32.0, cy=32.0, rot=-90.0):
    return [(cx + r * math.cos(math.radians(rot + i * 360.0 / n)),
             cy + r * math.sin(math.radians(rot + i * 360.0 / n)))
            for i in range(n)]


def _mp_picture(asset):
    """Own drawing for a ready-made picture card.

    The original pictures are Flash vector shapes; the ones with a plain
    geometric meaning are drawn here (colour swatch, shape, numeral), the
    food items use the system emoji font. Unknown assets stay None.
    """
    name = (asset or '').replace('\\', '/').split('/')[-1]
    name = name.rsplit('.', 1)[0]
    if name.lower().startswith('pair_'):
        name = name[5:]
    key = name.replace('_', ' ').strip().lower()
    if not key:
        return None
    if key.isdigit() and 1 <= int(key) <= 20:
        return {'n': int(key)}
    if key in MP_COLOUR:
        c = MP_COLOUR[key]
        edge = '#5A5A5A' if key in ('white', 'silver') else '#00000033'
        return {'s': '<svg viewBox="0 0 64 64" xmlns="http://www.w3.org/2000/svg">'
                     f'<rect x="8" y="8" width="48" height="48" rx="5" fill="{c}" '
                     f'stroke="{edge}" stroke-width="1.5"/></svg>'}
    f = MP_SHAPE_FILL
    form = {
        'square': f'<rect x="10" y="10" width="44" height="44" fill="{f}"/>',
        'rectangle': f'<rect x="4" y="16" width="56" height="32" fill="{f}"/>',
        'circle': f'<circle cx="32" cy="32" r="23" fill="{f}"/>',
        'triangle': f'<polygon points="{_mp_poly([(32, 8), (57, 54), (7, 54)])}" fill="{f}"/>',
        'hexagon': f'<polygon points="{_mp_poly(_mp_ngon(6, 25))}" fill="{f}"/>',
        'octagon': f'<polygon points="{_mp_poly(_mp_ngon(8, 25, rot=-67.5))}" fill="{f}"/>',
        'rhombus': f'<polygon points="{_mp_poly([(32, 6), (58, 32), (32, 58), (6, 32)])}" fill="{f}"/>',
        'trapezium': f'<polygon points="{_mp_poly([(18, 14), (46, 14), (58, 50), (6, 50)])}" fill="{f}"/>',
        'parallelogram': f'<polygon points="{_mp_poly([(16, 16), (58, 16), (48, 48), (6, 48)])}" fill="{f}"/>',
        'semi circle': f'<path d="M7,46 A25,25 0 0 1 57,46 Z" fill="{f}"/>',
        'cylinder': (f'<rect x="14" y="16" width="36" height="32" fill="{f}"/>'
                     f'<ellipse cx="32" cy="16" rx="18" ry="6" fill="#E0501F"/>'
                     f'<ellipse cx="32" cy="48" rx="18" ry="6" fill="{f}"/>'),
        'sphere': ('<defs><radialGradient id="mp_sp" cx="35%" cy="30%" r="75%">'
                   '<stop offset="0" stop-color="#FF9A6A"/>'
                   f'<stop offset="1" stop-color="{f}"/></radialGradient></defs>'
                   '<circle cx="32" cy="32" r="24" fill="url(#mp_sp)"/>'),
    }.get(key)
    if form:
        return {'s': '<svg viewBox="0 0 64 64" xmlns="http://www.w3.org/2000/svg">'
                     + form + '</svg>'}
    emoji = {
        'grapes': '\U0001F347', 'green pepper': '\U0001FAD1', 'peas': '\U0001FADB',
        'apple': '\U0001F34E', 'bananas': '\U0001F34C', 'cherries': '\U0001F352',
        'lemon': '\U0001F34B', 'orange fruit': '\U0001F34A', 'strawberry': '\U0001F353',
        'tomato': '\U0001F345', 'eggs': '\U0001F95A', 'milk': '\U0001F95B',
        'bread': '\U0001F35E', 'potatoes': '\U0001F954',
    }.get(key)
    if emoji:
        return {'e': emoji}
    return None


def _mp_side(item):
    """One side of a pair: text, or a picture (own drawing / emoji / path)."""
    typ = (item.get('type') or 'Text').strip()
    val = (item.text or '').strip()
    if not val:
        return None
    if typ != 'Image':
        return {'t': val}
    return _mp_picture(val) or {'i': val}


def _mp_pairs(parent):
    """Pairs of one <pairs> block; empty placeholder slots are dropped."""
    out = []
    for pair in (parent.findall('pair') if parent is not None else ()):
        sides = [_mp_side(it) for it in pair.findall('item')]
        if len(sides) == 2 and all(sides):
            out.append(sides)
    return out


def _mp_library(guid):
    """Ready-made games of a library, per language folder (cached)."""
    if not guid:
        return {}
    if guid in MP_MENU:
        return MP_MENU[guid]
    bib = {}
    if ZF_ZIP is not None:
        namen = [n for n in ZF_ZIP.namelist()
                 if n.startswith('resources/%s/data/' % guid)]
        order = []
        for n in namen:
            if '/Menu_' not in n:
                continue
            try:
                txt = _zf_dekod(ZF_ZIP.read(n))
            except Exception:
                continue
            order = re.findall(r'dataFileName="([^"]+)"', txt)
            break
        for n in namen:
            if '/Game_' not in n or not n.endswith('.xml'):
                continue
            parts = n.split('/')
            if len(parts) < 5:
                continue
            lang, datei = parts[3], parts[4]
            try:
                root = ET.fromstring(_zf_dekod(ZF_ZIP.read(n)))
            except Exception:
                continue
            g = root.find('game')
            if g is None:
                continue
            pairs = _mp_pairs(g.find('pairs'))
            bib.setdefault(lang, []).append({
                'f': datei, 'name': g.get('name') or '',
                'icon': g.get('thumbnailPath') or '', 'pairs': pairs})
        rang = {d: i for i, d in enumerate(order)}
        for lang in bib:
            bib[lang].sort(key=lambda g: rang.get(g['f'], 999))
    MP_MENU[guid] = bib
    return bib


def _matching_pairs(o, mp):
    """Matching Pairs reproduction: tiles to flip, see mpInit()."""
    gs = (mp.get('gameState') or 'main_menu').strip()
    gt = (mp.get('gameType') or '').strip()
    game = mp.find('game')
    ug = mp.find('user_game')
    custom = _mp_pairs(ug.find('pairs') if ug is not None else None)
    drawn = _mp_pairs(game.find('pairs') if game is not None else None)
    own_title = ((ug.get('name') if ug is not None else '') or '').strip()
    title = ((game.get('name') if game is not None else '') or '').strip()
    try:
        maxpair = int(mp.get('maxPair') or 0)
    except ValueError:
        maxpair = 0
    if not maxpair:
        maxpair = 8 if gt == 'readymadeGame' else 6
    guid = (o.el.findtext('Source') or '').strip()
    _mp_library(guid)
    typ = 'readymade' if gt == 'readymadeGame' else ('custom' if custom else 'none')
    start = 'game' if gs == 'play_game' and (drawn or custom) else 'start'
    if typ == 'readymade' and gs == 'play_game' and drawn:
        start = 'game'
    data = {'start': start, 'type': typ, 'max': maxpair, 'title': title,
            'own': own_title, 'pairs': custom, 'game': drawn,
            'show': (mp.get('showAnswer') or '').lower() == 'true',
            'page': int(num(mp.get('selectedGamePage'), 1) or 1)}
    o.report['matching_pairs'] = o.report.get('matching_pairs', 0) + 1
    uid = (o.el.get('Id') or 'mp').replace('-', '')[:10]
    return [
        f'<g class="mp" data-mp="1" data-mp-w="{fmt(o.w)}" '
        f'data-mp-h="{fmt(o.h)}" data-mp-uid="{uid}" '
        f'data-mp-bib="{esc(guid)}" '
        f'data-mp-data="{_zf_attr(json.dumps(data, ensure_ascii=False))}">',
        f'<foreignObject class="mp-fo" x="0" y="0" width="{fmt(o.w)}" '
        f'height="{fmt(o.h)}">',
        '<div xmlns="http://www.w3.org/1999/xhtml" class="mp-win" '
        'data-mp-win=""></div></foreignObject></g>']


# ================================================ Abstimmungs-Widget
# <VotingWidget> (only file: `a sample file`).
# Layout and behaviour are measured from the original capture
# (Easiteach, 120 s / 60 fps, window 642x645 px at 1280x718):
#
# idle "press start to begin the vote"
# start countdown 3-2-1 (1.0 s each, blue ring runs down), button = stop
# vote "Vote now!" + four view buttons above the bar;
# every click on one of the three pills = ONE vote
# stop halts, does NOT reset; starting again continues
# reset is the third button from the right ("Reset this poll")
#
# All dimensions are video pixels; the conversion to the page is done by
# (o.h / 645) in the CSS. That way the ratios hold at any box size.
VW_H = 645.0                       # window height of the reference capture
# Colours of the answer pills: read from the video (legend/pills), the
# order comes from the <VotingData> (Vote1Color/Vote2Color/Vote3Color --
# topic keys, the XML holds no colour).
VW_COLORS = ('#1e91f9', '#d95913', '#82226f', '#d32f2f', '#2f9e44',
             '#c9a227', '#4a4ad8', '#8d6bd8', '#00a5b5', '#d94f9c')
VW_ANZ_MAX = 10                    # Handset-Tasten One..Nine + Zero
VW_VIEW = {'votingresults': 'results', 'results': 'results',
              'ergebnisse': 'results', 'tortendiagramm': 'pie', 'pie': 'pie',
              'piechart': 'pie', 'balkendiagramm': 'bar', 'bar': 'bar',
              'barchart': 'bar', 'tabelle': 'table', 'table': 'table'}


def _voting(o):
    """VotingWidget: voting window that counts clicks and shows charts.

    From the XML: the answers (`<Votes>/<VotingData>` with `ColorKey` and
    `<HandsetResponse>`), the session type (`SessionType`: Numbers -> handset
    numbers 1..n), the start view (`ActiveView`) and the two ticks
    (`ShowPercentage`, `ShowVotes`).

    The surface is HTML in the `<foreignObject>` (table, chart, buttons);
    the JavaScript (`vw*`) counts and draws the views."""
    st = o.el.find('Settings')
    sitzung = ((st.get('SessionType') if st is not None else '') or 'Numbers')
    labels, colors = [], []
    for i, vd in enumerate(o.el.findall('Votes/VotingData')):
        ant = vd.find('Option/HandsetResponse')
        labels.append((ant.text or '').strip() if ant is not None else '')
        colors.append(VW_COLORS[i % len(VW_COLORS)])
    if not labels:                       # no answers stored
        labels, colors = ['1', '2', '3'], list(VW_COLORS[:3])
    view = VW_VIEW.get((o.el.get('ActiveView') or '').lower(), 'results')
    mini = '1' if (o.el.get('ActiveView') or '').lower().startswith('minim') else '0'
    pct = '1' if (o.el.get('ShowPercentage') or '').lower() == 'true' else '0'
    ant = '1' if (o.el.get('ShowVotes') or '').lower() == 'true' else '0'
    anim = '1' if (o.el.get('DisplayMode') or '').lower() == 'animation' else '0'
    s = (o.h / 143.5) if mini == '1' else (o.h / VW_H)
    nr = 'letters' if sitzung.lower().startswith(('letter', 'alpha')) else 'numbers'
    ans_buttons = ''.join(
        f'<button class="vw-vbtn" data-vwview="{k}">'
        f'<span data-i18n="vw_{k}">{k}</span>{VW_VIEW_ICON[k]}</button>'
        for k in ('pie', 'bar', 'table', 'results'))
    o.report['voting'] = o.report.get('voting', 0) + 1
    o.report['voting_answers'] = len(labels)
    if mini == '1':
        o.report['voting_mini'] = o.report.get('voting_mini', 0) + 1
    out = [f'<g class="vw" data-vw="1" data-view="{view}" data-pct="{pct}" '
           f'data-ans="{ant}" data-anim="{anim}" data-nr="{nr}" '
           f'data-mini="{mini}" data-anz="{len(labels)}" '
           f'data-w="{fmt(o.w)}" data-h="{fmt(o.h)}" '
           f'data-farbe="{";".join(colors)}" '
           f'data-lbl="{";".join(labels)}">']
    out.append(f'<foreignObject x="0" y="0" width="{fmt(o.w)}" '
               f'height="{fmt(o.h)}">')
    out.append('<div class="vw-wrap" xmlns="http://www.w3.org/1999/xhtml">')
    out.append(f'<div class="vw-win" xmlns="http://www.w3.org/1999/xhtml" '
               f'data-mini="{mini}" '
               f'style="--s:{s:.5f};font-size:{max(6.0, 13 * s):.2f}px">')
    # --- Titelleiste
    # NO voting-device icon in the title bar: the symbol was incomplete
    # and did not belong there.
    out.append('<div class="vw-tb">'
               '<span class="vw-title" data-i18n="vw_title">Voting results</span></div>')
    # --- body: header + stage
    out.append('<div class="vw-body"><div class="vw-head" data-vwhdr>')
    out.append('<span data-i18n="vw_nosession">No session</span></div>')
    out.append('<div class="vw-stage" data-vwstage><div class="vw-hint" '
               'data-i18n="vw_hint">Press the Start button to begin voting</div>'
               '</div></div>')
    # --- view buttons (visible only during/after a session)
    out.append(f'<div class="vw-views" data-vwviews hidden>{ans_buttons}</div>')
    # --- bottom bar: start/stop, handset + pills, on the right the three
    out.append('<div class="vw-bar">')
    out.append('<button class="vw-start" data-vwcmd="start" data-vwgo="1" '
               'data-i18n-title="vw_start">'
               '<span class="vw-ring"></span><span class="vw-glyph"></span></button>')
    # NO handset icon right of the start/stop button (unnecessary,
    # the voting device is meant for voting devices).
    # pills are built by the JavaScript (vwPillen) -- count and label style
    # are changeable in the gear dialog (one sample: 2 to 10 answers).
    out.append('<span class="vw-pills" data-vwpills></span>')
    out.append('<span class="vw-spacer"></span>')
    out.append('<button class="vw-ico-btn" data-vwcmd="reset" '
               'data-i18n-title="vw_reset">'
               '<svg viewBox="0 0 24 24"><g fill="none" stroke="#cfccd8" '
               'stroke-width="1.6" stroke-linecap="round">'
               '<path d="M19 12a7 7 0 1 1-2.5-5.4"/>'
               '<path d="M19 4.5V9h-4.5"/></g></svg></button>')
    out.append('<button class="vw-ico-btn" data-vwcmd="settings" '
               'data-i18n-title="vw_settings">'
               # Real gear ("the symbol ... is not a sun"):
               # filled gear ring with an inner hole, fill-rule evenodd.
               '<svg viewBox="0 0 24 24"><path fill="#cfccd8" fill-rule="evenodd" '
               'd="M19.14 12.94c.04-.3.06-.61.06-.94s-.02-.64-.07-.94l2.03-1.58'
               'c.18-.14.23-.41.12-.61l-1.92-3.32c-.12-.22-.37-.29-.59-.22l-2.39.96'
               'c-.5-.38-1.03-.7-1.62-.94l-.36-2.54c-.04-.24-.24-.41-.48-.41h-3.84'
               'c-.24 0-.43.17-.47.41l-.36 2.54c-.59.24-1.13.57-1.62.94l-2.39-.96'
               'c-.22-.08-.47 0-.59.22L2.74 8.87c-.12.21-.08.47.12.61l2.03 1.58'
               'c-.05.3-.09.63-.09.94s.02.64.07.94l-2.03 1.58c-.18.14-.23.41-.12.61'
               'l1.92 3.32c.12.22.37.29.59.22l2.39-.96c.5.38 1.03.7 1.62.94l.36 2.54'
               'c.05.24.24.41.48.41h3.84c.24 0 .44-.17.47-.41l.36-2.54'
               'c.59-.24 1.13-.56 1.62-.94l2.39.96c.22.08.47 0 .59-.22l1.92-3.32'
               'c.12-.22.07-.47-.12-.61l-2.01-1.58zM12 15.6c-1.98 0-3.6-1.62-3.6-3.6'
               's1.62-3.6 3.6-3.6 3.6 1.62 3.6 3.6-1.62 3.6-3.6 3.6z"/></svg></button>')
    out.append('<button class="vw-ico-btn" data-vwcmd="full" '
               'data-i18n-title="vw_full">'
               '<svg viewBox="0 0 24 24"><g fill="none" stroke="#cfccd8" '
               'stroke-width="1.8" stroke-linecap="round">'
               '<path d="M4 9V4h5M20 9V4h-5M4 15v5h5M20 15v5h-5"/></g>'
               '</svg></button>')
    out.append('</div>')
    # --- settings (gear): ONLY the question type with the count. The
    # has cancelled the other groups of the original ("Re_",
    # "Antwort-Einstellungen", "Zeitlich festgelegte Antwort").
    out.append('<div class="vw-dlg" data-vwdlg hidden><div class="vw-dlgbox">'
               '<div class="vw-dlgh" data-i18n="vw_qtype">Question type</div>'
               '<label class="vw-dlgrow"><input type="radio" name="vwnr" '
               'value="numbers" data-vwnr><b>123</b>'
               '<span data-i18n="vw_from">1 to</span>'
               '<input type="number" class="vw-anz" data-vwanz min="2" '
               f'max="{VW_ANZ_MAX}" step="1"></label>'
               '<label class="vw-dlgrow"><input type="radio" name="vwnr" '
               'value="letters" data-vwnr><b>ABC</b>'
               '<span data-i18n="vw_froma">A to</span>'
               '<input type="text" class="vw-anz" data-vwanzl maxlength="1" '
               'autocomplete="off" spellcheck="false"></label>'
               '<div class="vw-dlgf">'
               '<button class="vw-ok" data-vwcmd="dlgok" '
               'data-i18n="vw_ok">OK</button>'
               '<button data-vwcmd="dlgcancel" '
               'data-i18n="vw_cancel">Cancel</button></div>'
               '</div></div>')
    # --- Compact view: different layout, not
    # only the bar. Layout measured 1:1 from two original captures
    # (340x250 with two rows, 340x160 with one): large round start button
    # left (d 100), next to it a green tick + vote count, on the right the
    # ((.)) icon and two small buttons (fullscreen, hand), below a
    # rounded panel with the answers in a grid (5 per row, d 44).
    out.append('</div>')          # close .vw-win: .vk is a SIBLING
    out.append('<div class="vk" data-vk hidden>'
               '<div class="vk-kopf">'
               '<button class="vk-start" data-vwcmd="start" '
               'data-i18n-title="vw_start"><span class="vk-glyph"></span></button>'
               '<div class="vk-zaehler"><span class="vk-haken">✓</span>'
               '<b data-vkzahl>0</b></div>'
               # Only the fullscreen button: hand button and voting-device icon
               # are removed on request (the device is for
               # meant for voting devices, on screen it only takes space).
               '<button class="vk-btn" data-vwcmd="full" '
               'data-i18n-title="vw_full"><svg viewBox="0 0 24 24">'
               '<g fill="none" stroke="#e9e7ef" stroke-width="2.4" '
               'stroke-linecap="round"><path d="M4 4h6M4 4v6M20 4h-6M20 4v6'
               'M4 20h6M4 20v-6M20 20h-6M20 20v-6"/></g></svg></button>'
               '</div>'
               '<div class="vk-panel"><div class="vk-pillen" data-vkpillen>'
               '</div></div></div>')
    out.append('</div></foreignObject></g>')
    return out


VW_VIEW_ICON = {
    'pie': ('<svg viewBox="0 0 24 24"><path d="M12 3a9 9 0 1 0 9 9h-9z" '
            'fill="#1e91f9"/><path d="M12 3v9h9A9 9 0 0 0 12 3z" '
            'fill="#82226f"/></svg>'),
    'bar': ('<svg viewBox="0 0 24 24"><rect x="4" y="11" width="4" '
            'height="9" fill="#1e91f9"/><rect x="10" y="7" width="4" '
            'height="13" fill="#d95913"/><rect x="16" y="14" width="4" '
            'height="6" fill="#82226f"/></svg>'),
    'table': ('<svg viewBox="0 0 24 24"><g fill="#cfccd8">'
              '<rect x="3" y="5" width="18" height="3"/></g>'
              '<g fill="none" stroke="#cfccd8" stroke-width="1.2">'
              '<rect x="3" y="8" width="18" height="11"/>'
              '<path d="M9 8v11M15 8v11M3 13h18"/></g></svg>'),
    'results': ('<svg viewBox="0 0 24 24"><g fill="#cfccd8">'
                '<rect x="3" y="5" width="18" height="3"/></g>'
                '<g fill="none" stroke="#cfccd8" stroke-width="1.2">'
                '<rect x="3" y="8" width="18" height="11"/>'
                '<path d="M12 8v11M3 13h18"/></g></svg>'),
}


# ------------------------------------------- Online video and browser window
# The .etng marries board and internet: `<OnlineVideo CurrentUrl="...">` is
# an embedded player, `<Browser CurrentUrl="...">` a window onto a
# whole web page. Both carry NO drawing, no file, no still image --
# the archive holds only the address, the content is and stays live.
#
# what can be shown as an iframe becomes a
# iframe AT THE XML POSITION and stays there ("the objects need not
# be movable" -- an iframe eats the mouse, dragging no longer works);
# everything else becomes a white box with the URL inside.
#
# No network check while building (the file must stay reproducible and
# buildable offline). The boundary therefore lies in the element itself: `OnlineVideo` is
# by definition a player (YouTube/Vimeo allow embedding, measured: embed
# loads in the <foreignObject>), `Browser` is a foreign web page -- that may
# not be embedded (measured: hamburg1.de sends `X-Frame-Options: SAMEORIGIN`).
WEBBOX_EDGE = '#b6bcc7'


def web_url(u):
    """Turn an address from the XML into an iframe-suitable form -- otherwise
    unchanged. 'http://' becomes 'https://' (the targets redirect there
    themselves, measured on hamburg1.de), '//host/...' gets the missing scheme."""
    u = (u or '').strip()
    if not u:
        return ''
    if u.startswith('//'):
        return 'https:' + u
    if u.lower().startswith('http://'):
        return 'https://' + u[7:]
    return u


def _online_video(o):
    """<OnlineVideo> = iframe in the object box (needs a network)."""
    u = web_url(o.el.get('CurrentUrl'))
    if not u:
        o.report['online_without_url'] = o.report.get('online_without_url', 0) + 1
        return []
    o.report['online_video'] = o.report.get('online_video', 0) + 1
    a = html.escape(u, quote=True)
    o.zusatz = f' data-online="1" data-url="{a}"'
    return [f'<foreignObject x="0" y="0" width="{fmt(o.w)}" height="{fmt(o.h)}">'
            f'<div xmlns="http://www.w3.org/1999/xhtml" '
            f'style="width:{fmt(o.w)}px;height:{fmt(o.h)}px;overflow:hidden">'
            f'<iframe src="{a}" title="{a}" '
            f'style="width:100%;height:100%;border:0;display:block" '
            f'allow="accelerometer; autoplay; clipboard-write; encrypted-media; '
            f'gyroscope; picture-in-picture; fullscreen" allowfullscreen="allowfullscreen" '
            f'referrerpolicy="strict-origin-when-cross-origin"></iframe>'
            f'</div></foreignObject>']


def _webbox(o):
    """<Browser> = white box with the URL (not embeddable)."""
    u = web_url(o.el.get('CurrentUrl'))
    if not u:
        o.report['online_without_url'] = o.report.get('online_without_url', 0) + 1
        return []
    o.report['browser_window'] = o.report.get('browser_window', 0) + 1
    if (o.el.get('IsBrowserFrameHidden') or '').lower() == 'false':
        # Easiteach then draws its own frame (title bar, back/forward,
        # address field). NOT reproduced: the box shows the address
        # anyway. Only report it.
        o.report['browser_frame'] = o.report.get('browser_frame', 0) + 1
    a = html.escape(u, quote=True)
    o.zusatz = f' data-webbox="1" data-url="{a}"'
    # font size from the box (the page scales, px = page coordinates).
    fs = max(11.0, min(o.h * 0.10, o.w * 0.045))
    return [f'<rect x="0" y="0" width="{fmt(o.w)}" height="{fmt(o.h)}" '
            f'fill="#ffffff" stroke="{WEBBOX_EDGE}" stroke-width="1"/>'
            f'<foreignObject x="0" y="0" width="{fmt(o.w)}" height="{fmt(o.h)}">'
            f'<div xmlns="http://www.w3.org/1999/xhtml" '
            f'style="width:{fmt(o.w)}px;height:{fmt(o.h)}px;box-sizing:border-box;'
            f'display:flex;align-items:center;justify-content:center;padding:4% 6%;'
            f'font-family:Arial,Helvetica,sans-serif;font-size:{fmt(fs)}px;'
            f'line-height:1.35;color:#3b3f46;text-align:center;word-break:break-all">'
            f'{esc(u)}</div></foreignObject>']


SHAPES = {
    'VotingWidget': _voting,
    'OnlineVideo': _online_video,
    'Browser': _webbox,
    'Image': _image,
    'Audio': _audio,
    'Circle': _circle,
    'Ellipse': _circle,
    'Polygon': _polygon,
    'Drawing': _drawing,
    'CreativePen': _creative_pen,
    'Line': _line,
    'RoundedRectangle': _rounded_rect,
    'SpeechBubble': _bubble,
    'Group': _group,
    'Text': _text,
    'XrayWidget': _xray,
    'Table': _table,
    'Label': _label,
    'NumberGrid': _number_grid,
    'BackgroundImage': _background_image,
    'Ruler': _ruler,
    # --- Addons: eigene XML-Elemente ---
    'SetSquare': _set_square,
    'HalfProtractor': _half_protractor,
    'FullProtractor': _full_protractor,
    'Calliper': _calliper,
    'Compass': _compass,
    'NumberLine': _nr_line,
    'Fraction': _bruchzahl,
    'BeginCard': _card_start,
    'EndCard': _card_end,
    'Document': _document,
    'Widget': _picture_reveal,
}
for _g in GLYPHS:
    SHAPES[_g] = _glyph

# Effects: what is declared as an effect in the XML is passed along as a
# data attribute and handled in the JavaScript.
EFFECT_TAGS = {'InvertColourEffect': 'invert-colour',
                # Additive from the XML (out = in + B), measured against the
                # Easiteach preview -> as an SVG filter, not a click effect.
                'BrightnessContrastEffect': 'brightness-contrast'}

# <Behaviors><Tool Type="..."/></Behaviors>: this is how the tool
# icons are built (pen, presentation mode...).
# tool kinds = operating patterns (modes). The basis is the tool catalogue
# `one sample.etng` (32 icons, one from the Easiteach palette each): the names
# were all there, these here are built. What is missing is DELIBERATELY open and
# is discussed separately (spotlight, curtain, text, gradient...).
TOOL_TYPES = {'BluePen': 'pen', 'Pen': 'pen', 'InkingPen': 'pen',
              # Every other "*Pen" kind is a PEN as well (see tool_art):
              # `a sample page` bringt <Tool Type="BlackPen">.
              'PlayMode': 'play', 'Present': 'play', 'Presentation': 'play',
              # select mode is our normal state (there is no
              # selection box): tapping/moving objects IS the selection.
              'Select': 'play',
              'ResetPage': 'reset', 'Reset': 'reset', 'ClearPage': 'reset',
              # TextToSpeechMode: two modes of the file --
              # either interactive (play) OR read the text box (tts).
              'TextToSpeechMode': 'tts', 'TextToSpeech': 'tts',
              # handwriting mode: Easiteach recognises the
              # handwriting after a writing pause and turns it into text.
              # Recognition needs a model -- in a single
              # offline file there is none. Therefore the pen is the
              # equivalent: the icon switches to pen mode, the
              # handwriting stays handwriting (option (a),
              # decision on (b) "pause -> text box" is still open).
              'HandwritingMode': 'pen',
              # Highlighter: wide, translucent stroke in the colour that
              # stands in the NAME (the format does not store it).
              'PinkHighlighter': 'marker', 'BlueHighlighter': 'marker',
              # Drawing shapes: dragging creates a new object.
              'StraightLine': 'linie', 'SquareShape': 'rechteck',
              'CircleShape': 'kreis',
              # Scribble -> clean shape: the user draws a rough triangle, the GUI
              # turns it into a proper one.
              'ShapeRecognition': 'erkennung',
              # Fill: click colours the area that was hit.
              'BlackFill': 'fuellen', 'RedFill': 'fuellen',
              'GreenFill': 'fuellen', 'BlueFill': 'fuellen',
              # View: OVERLAYS above the page, not objects of the
              # file -- they vanish completely when switched off.
              'SpotlightMode': 'spotlight', 'CurtainMode': 'vorhang',
              # measuring: DimensionMode is EXACTLY our measuring pen --
              # the name was missing so far, which is why the measuring pen hung on
              # the lines of the page instead of the icon. InternalAngleMode is
              # the protractor (vertex + two legs).
              'DimensionMode': 'dist', 'InternalAngleMode': 'winkel',
              # Text/speech: CreateText creates a text field, WordWallet
              # switches the word bank of the page on and off.
              'CreateText': 'text', 'WordWallet': 'wortbank',
              # ClozeMode: a click on a word turns it into a gap, the
              # word moves into the word bank.
              'ClozeMode': 'cloze',
              # Document: undo/redo via a snapshot stack, Delete
              # deletes the tapped object (with history, i.e. undoable).
              'Undo': 'undo', 'Redo': 'redo', 'Delete': 'delete',
              'AddPage': 'addpage'}

# colour sits in the NAME of the tool, not in the file: `<Tool Type>` has
# no colour entry. For the marker the name is the more reliable source -- the
# highlighter icon is almost white, `nib_color` would fail on it.
FILL_COLORS = {'blackfill': '#000000', 'redfill': '#d40000',
                'greenfill': '#0a8f0a', 'bluefill': '#1f5fbf'}
MARKER_COLORS = {'pinkhighlighter': '#ff5fa2', 'bluehighlighter': '#2f9bea'}


# structural child nodes of an object: content/style, neither effect nor
# geometry. Everything else that hangs directly on the object and has no geometry
# is a foreign tag (e.g. VibrateAnimation in a sample file) -- it is
# COUNTED and reported, but not reproduced.
STRUKTUR_KIND = {'Behaviors', 'State', 'ElementText', 'Content', 'Stroke', 'Font',
                 'ReadOnly', 'HighLights', 'Children', 'Source', 'TextContent',
                 'Size', 'ScalingFactor', 'Text',
                 # Label (NumberGrid/number line): writing direction, not an effect.
                 # Without this entry the report said 121x '?FlowDirection'.
                 'FlowDirection',
                 # word cards (BeginCard/EndCard): aspect ratio switch.
                 'KeepAspectRatio',
# VotingWidget: settings and answer list (in _voting,
#   evaluated) -- no foreign nodes, so do not report.
                 'Settings', 'Votes',
                 # OnlineVideo: the copy HTML of the embed. The same content
                 # like CurrentUrl, only as an <iframe...> snippet for the
                 # clipboard -- no effect, no foreign node.
                 'EmbedLink', 'CurrentUrl'}


def tool_kind(t):
    """<Tool Type="..."> -> 'pen' | 'play' | 'reset' | 'tts'.

    In general: every kind whose name ends in "Pen" is a pen -- the format only
    names the colour variant with it (BluePen, BlackPen, InkingPen, ...).
    Evidence: a sample page has <BlackPen> on page 1 (icon with a black nib), on
    pages 2-4 <BluePen>. Before, BlackPen fell through the table and became
    data-tool="blackpen" -- the click on the pen icon switched to presentation
    mode instead of the pen (page 1 was not writable)."""
    if t in TOOL_TYPES:
        return TOOL_TYPES[t]
    kind = (t or '').lower()
    # Every kind starting with "TextToSpeech" is the same read-aloud mode.
    # evidence: the "read aloud" icon carries the TTS mode.
    # two things -- the group `TextToSpeechMode`, the icon in it
    # `TextToSpeechWordMode` (the more common Easiteach icon, visually
    # chosen). The teacher is the authority: it activates ONLY the
    # known mode, not word-by-word reading.
    if kind.startswith('texttospeech'):
        return 'tts'
    # General rules instead of a per-item list: the format names colour and
    # tool in the type name (`RedFill`, `GreenFill`, `*Highlighter`).
    if kind.endswith('fill'):
        return 'fuellen'
    if kind.endswith('highlighter'):
        return 'marker'
    return 'pen' if kind.endswith('pen') else kind


def effects_of(el):
    found = []
    for child in el:
        if child.tag in EFFECT_TAGS:
            found.append(EFFECT_TAGS[child.tag])
        elif child.tag == 'ColourKeyEffect':
            # Sits DIRECTLY on the image (not in <Behaviors>) and acts on the
            # pixels, not on the click (colour_key).
            found.append('colourkey')
        elif child.tag == 'VibrateAnimation':
            # implemented (values come from the format) -- it is evaluated
            # in vib_of; here only counted so the report shows it.
            found.append('vibrate')
        elif child.tag == 'BlurEffect':
            # Sits DIRECTLY on the object (jesus page 3: the palm tree image) and
            # acts on the pixels like BrightnessContrast -- as an SVG filter,
            # no click effect (blur_of/element_svg).
            found.append('blur')
        elif child.tag == 'FollowPathAnimation':
            # movement along a path (bahn_of) -- no click effect,
            # runs by itself (AnimateOnClick controls that).
            found.append('motion_path')
        elif (child.tag not in STRUKTUR_KIND
              and child.tag not in SHAPES
              and not (child.get('Points') or child.get('PointsAsString'))):
            # Foreign node on object level (animation etc.): only count --
            # the '?' sorts it out again in the JavaScript (no behaviour).
            found.append('?' + child.tag)
        elif child.tag == 'Behaviors':
            for b in child:
                if b.tag == 'EnableDisableEffect':
                    # Effects are switchable: IsDefaultStartState says whether the
                    # effect is ON at the start; Target names the object whose
                    # effect is switched (empty/zero = its own).
                    found.append('effect:' + ('on' if b.get('IsDefaultStartState') == 'True' else 'off'))
                elif b.tag == 'Tool':
                    t = b.get('Type') or ''
                    found.append('tool:' + tool_kind(t))
                elif b.tag == 'ObjectOrder' and b.get('Target'):
                    found.append('order')          # layer game, see data-schaltet
                elif b.tag == 'ColourKeyEffect':
                    # No click effect: applied to the IMAGE PIXELS
                    # (hide colour, see colour_key). Count only.
                    found.append('colourkey')
                elif b.tag == 'ShowHide':
                    # Click hides / shows -- emitted as data-showhide(-auf),
                    # so it does not belong in the list of
                    # unknown nodes ('?ShowHide' in the report before).
                    found.append('showhide-umschalter')
                elif b.tag == 'NextPrevious':
                    # Click pages forward/back ("next" sign of the
                    # sample file) -> data-nav, no click effect.
                    found.append('nextprevious')
                elif (b.tag == 'Link' and (b.get('Type') or '') == 'Internal'
                      and (b.get('URL') or '').startswith('#')):
                    # Page reference (a sample file: info icon and arrow jump
                    # to the neighbouring page). URL = "#<Page Id>". That becomes
                    # data-goto -- the click shows the page.
                    found.append('page_link')
                elif (b.tag == 'Link' and (b.get('Type') or '') == 'External'
                      and (b.get('URL') or '')):
                    # Externer Weblink (`a sample file`:
                    # www.cbiproject.net). A click opens
                    # the address in a NEW tab.
                    found.append('external_link')
                elif b.tag in EFFECT_TAGS:
                    found.append(EFFECT_TAGS[b.tag])
                else:
                    found.append('?' + b.tag)
    return found


def vib_of(el):
    """VibrateAnimation -> data attributes + CSS variables.

    All values from the format; the MEANING is measured on a sample file
    against an Easiteach video (three objects, 30 s, 60 fps, motion signals per
    object band):

      ContinuousVibration="true" (+ RepeatBehavior Mode="Forever", without
                               Duration) -> continuous wobble; the star was
                               active throughout, longest rest 0.18 s
                               (= standstill at the turning points / noise)
      Pulse="1" / Pulse="10"     -> pulse every N SECONDS. Proven:
                                   cross (1): pauses of 0.18-0.25 s, ~26 of
                                   them in 30 s -> period 1.0 s.
                                   flash (10): pulse starts 2.30 / 12.30 /
                                   22.30 s -> period exactly 10.0 s.
                                   NOT "N pulses total", NOT "N pulses within
                                   Duration" (both from the earlier, wrong
                                   reading -- the video disproves it).
      RepeatBehavior@Duration="0:0:0.75"
                                   -> DURATION OF ONE pulse event: flash burst
                                   2.30..3.05 s = 0.75 s, then pause until the
                                   next pulse (period - duration).
      AnimationTime="100"          -> ms per direction; AutoReverse="true" =>
                                   forth and back => wobble cycle 2 x 100 ms.
                                   (the video shows motion updates every 50 ms
                                   = 20 Hz rendering; that is the sampling
                                   rate, not the pulse duration.)
      AnimateOnClick="false"      -> start on page load (always animate);
                                   "true" -> only on click
      Points                      -> path; first edge = object origin,
                                   amplitude = last minus first point (6 px, y=0)"""
    vib = el.find('VibrateAnimation')
    if vib is None:
        return '', ''
    weg = points(vib.findtext('Points') or '')
    dx = dy = 0.0
    if len(weg) >= 2:
        dx = weg[-1][0] - weg[0][0]
        dy = weg[-1][1] - weg[0][1]
    cfg = vib.find('AnimationConfiguration')
    zeit = int(num(cfg.get('AnimationTime'), 100)) if cfg is not None else 100
    click = 1 if (cfg is not None and cfg.get('AnimateOnClick') == 'True') else 0
    duration = 0.75
    modus = ''
    rep = cfg.find('RepeatBehavior') if cfg is not None else None
    if rep is not None:
        modus = rep.get('Mode') or ''
        m = re.match(r'(\d+):(\d+):(\d+(?:\.\d+)?)', rep.get('Duration') or '')
        if m:
            duration = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    # continuous = ContinuousVibration OR RepeatBehavior "Forever"
    # (star: both; the combination Forever without Duration is by definition
    # continuous vibration, even if ContinuousVibration should be missing)
    kontr = 1 if (vib.get('ContinuousVibration') == 'True'
                  or modus == 'Forever') else 0
    puls = num(vib.get('Pulse'), 0)      # 0 = no Pulse attribute (continuous)
    extra = (f' data-vib="1" data-vibp="{fmt(puls)}" data-vibt="{zeit}"'
             f' data-vibk="{click}" data-vibc="{kontr}"')
    stil = f'--vib-x:{fmt(dx)}px;--vib-y:{fmt(dy)}px;--vib-dauer:{fmt(duration)}s;'
    return extra, stil


# ============================================================== Bahn-Animation
# <FollowPathAnimation Target="<Id of the path object>">
# <Points>x1,y1,x2,y2,...</Points>
# <AnimationConfiguration AnimationTime="30000" AutoReverse="true"
# AnimateOnClick="false"><RepeatBehavior Mode="Forever"
# /></AnimationConfiguration></FollowPathAnimation>
# Evidence: `a sample file` page 1 -- the figure floats over the book
# (3152 points, first point = object position 744.09/143.24, path length 1418 px,
# AnimationTime 30 000 ms, AutoReverse, Forever, no click). The path object
# itself is a <Drawing> with stroke alpha 00 -- invisible on the page,
# it only describes the path.
BAHN_TOL = float(os.environ.get('ETNG_BAHN_TOL', '0.5'))


def _curve(pts, tol=BAHN_TOL):
    """Douglas-Peucker (iterative): keep only the shape-carrying points.

    The path comes from the mouse (1.3 px steps, many repetitions) -- 3152
    points would be needlessly large as a path string. `tol` is in page pixels,
    i.e. a statement about the shape, not about the amount of data."""
    if len(pts) < 3:
        return pts
    halten = [False] * len(pts)
    halten[0] = halten[-1] = True
    stapel = [(0, len(pts) - 1)]
    while stapel:
        a, b = stapel.pop()
        (x1, y1), (x2, y2) = pts[a], pts[b]
        dx, dy = x2 - x1, y2 - y1
        n = math.hypot(dx, dy)
        best, idx = -1.0, -1
        for i in range(a + 1, b):
            px, py = pts[i]
            d = (math.hypot(px - x1, py - y1) if n == 0
                 else abs(dy * (px - x1) - dx * (py - y1)) / n)
            if d > best:
                best, idx = d, i
        if best > tol and idx > 0:
            halten[idx] = True
            stapel.append((a, idx))
            stapel.append((idx, b))
    return [p for p, h in zip(pts, halten) if h]


def motion_of(el, o):
    """<FollowPathAnimation> -> <animateMotion> (path in object coordinates).

    Measured (Chrome/SMIL): the browser appends the movement BEHIND the
    object's own transform -- with `rotate(45)` the path rotates along, with
    `scale(2)` it is stretched. Therefore the page path is related to the
    object origin (Left/Top); with RotateAngle=0 that is identical to the page
    coordinates of the XML (the case in this file).

    AutoReverse appends the way back to THE SAME path -- one round = forth and
    back, as in Easiteach (AnimationTime = duration of ONE direction)."""
    fpa = el.find('FollowPathAnimation')
    if fpa is None:
        return ''
    raw = points(fpa.findtext('Points') or '')
    pts = []
    for p in raw:                                    # Mauspfad: Duplikate weg
        if not pts or abs(p[0] - pts[-1][0]) > 1e-6 or abs(p[1] - pts[-1][1]) > 1e-6:
            pts.append(p)
    if len(pts) < 2:
        return ''
    pts = _curve(pts)
    cfg = fpa.find('AnimationConfiguration')
    t_ms = num(cfg.get('AnimationTime'), 1000) if cfg is not None else 1000
    auto = (cfg is not None and (cfg.get('AutoReverse') or '').lower() == 'true')
    click = (cfg is not None and (cfg.get('AnimateOnClick') or '').lower() == 'true')
    rep = cfg.find('RepeatBehavior') if cfg is not None else None
    modus = ((rep.get('Mode') if rep is not None else '') or '')
    wieder = 'indefinite'
    if modus != 'Forever' and rep is not None:
        m = re.match(r'(\d+):(\d+):(\d+(?:\.\d+)?)', rep.get('Duration') or '')
        if m:
            gesamt = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
            zyklus = max(0.001, t_ms / 1000.0 * (2 if auto else 1))
            wieder = f'{max(1, round(gesamt / zyklus))}'
    weg = [(x - o.x, y - o.y) for x, y in pts]
    if auto:
        weg = weg + list(reversed(weg[:-1]))       # Rueckweg derselben Runde
    d = f'M{fmt(weg[0][0])},{fmt(weg[0][1])}' + ''.join(
        f' L{fmt(x)},{fmt(y)}' for x, y in weg[1:])
    duration = max(0.1, t_ms / 1000.0 * (2 if auto else 1))
    o.report['motion_path'] = o.report.get('motion_path', 0) + 1
    o.report['path_points'] = o.report.get('path_points', 0) + len(pts)
    return (f'<animateMotion data-bahn="1" data-bahnt="{fmt(t_ms)}" '
            f'data-bahnr="{1 if auto else 0}" data-bahnp="{len(pts)}" '
            f'path="{d}" dur="{fmt(duration)}s" repeatCount="{wieder}" '
            f'rotate="0" begin="{"indefinite" if click else "0s"}"/>')


# =============================================================== one object
def element_svg(el, assets, report, by_id=None, page_els=None, profile=None, z=None):
    o = Obj(el, assets, report, by_id, page_els, profile)
    # Reflection (offener Punkt 4, erste echte Werte in `a sample file`):
    # YAxis = mirroring about the vertical axis (the right blackbird is the mirrored
    # left one -- in the preview both look at each other). Mirroring happens INSIDE
    # the object box: shift by the box width/height, then scale
    # negatively; translate/rotate of the object position stays before that unchanged.
    refl = el.get('Reflection') or 'None'
    # Several axes come as a flag list: `Reflection="XAxis, YAxis"`.
    _fl = {t.strip() for t in refl.split(',') if t.strip()}
    # EXCEPTION `<Line>`: lines are NOT mirrored. Evidence: the red X on
    # page 4 of `a sample file` consists of
    # TWO lines that are exactly the two diagonals of the box --
    # d8b826ac (16.9/395.1 -> 397.7/17.0) = "/" with Reflection="XAxis"
    # 726ba22c (397.7/395.1 -> 16.9/17.0) = "\\" with "XAxis, YAxis"
    # A vertical mirroring turns "/" into "\\" as well -- so the X collapses
    # into ONE bar (reported: "crossed out by only one red bar
    # "). In the original the X stands, so the stored geometry
    # applies unchanged. (For images and speech bubbles Reflection is
    # proven: a sample file, solution images, bubbles in this file.)
    if el.tag == 'Line':
        _fl = set()
        if refl not in ('None', ''):
            report['line_reflection_ignored'] = report.get('line_reflection_ignored', 0) + 1
    spiegel = ''
    if 'YAxis' in _fl or 'Both' in _fl:
        spiegel += f' translate({fmt(o.w)},0) scale(-1,1)'
    if 'XAxis' in _fl or 'Both' in _fl:
        spiegel += f' translate(0,{fmt(o.h)}) scale(1,-1)'
    if spiegel:
        report['reflection'] = report.get('reflection', 0) + 1
    # target of a ShowHide (foreign target): visibility drives the
    # class, not the stored opacity -- otherwise the object would stay
    # invisible after revealing (the attribute opacity="0" is still there and
    # g.versteckt{opacity:0!important} only works in one direction).
    _shziel = report.get('_showhide_start', {}).get(el.get('Id'))
    # An object with its OWN <ShowHide> controls its visibility via the
    # class. The stored `Opacity="0"` must then NOT be written as an attribute
    # -- otherwise the object stays invisible forever, even
    # when the click removes the class (`one sample` row 4 slot 6:
    # in Easiteach it becomes visible, in the HTML it stayed away). Same lesson as
    # This applies to FOREIGN controlled targets.
    _hat_sh = any(b.tag == 'ShowHide'
                  for beh in el.findall('Behaviors') for b in beh)
    _op_attr, _klasse = '', 'obj'
    if _shziel is None:
        if o.opacity < 1 and not _hat_sh:
            _op_attr = f'opacity="{o.opacity:g}" '
    else:
        _klasse = 'obj' + ('' if _shziel else ' versteckt')
    parts = [f'<g class="{_klasse}" data-lock="{o.lock}" data-x="{o.x:.4f}" data-y="{o.y:.4f}" '
             + _op_attr
             + f'transform="translate({o.x:.4f},{o.y:.4f})'
             + (f' rotate({o.rot:.4f},{o.w / 2:.3f},{o.h / 2:.3f})' if abs(o.rot) > 1e-6 else '')
             + spiegel
             + f'"' + (f' data-spiegel="{spiegel}"' if spiegel else '')
             + (f' data-fill="{o.fill}"' if o.fill != 'none' else '') + '>']

    handler = SHAPES.get(o.tag)
    if handler is None:
        if el.get('Points') or el.get('PointsAsString'):
            handler = _polygon          # unknown shape with geometry: polygon
        else:
            report['unsupported'].add(o.tag)
            handler = None
    if handler:
        fx = effects_of(el)
        for f in fx:
            report['effects'][f] = report['effects'].get(f, 0) + 1
        # 'order' runs via data-schaltet, 'vibrate' via data-vib -- both
        # do not belong in data-effect (otherwise clickable although no effect).
        eff = [f for f in fx if not f.startswith('?') and not f.startswith('tool:')
               and f not in ('order', 'vibrate', 'brightness-contrast',
                             'page_link', 'showhide-umschalter', 'colourkey')]
        ve, vs = vib_of(el)      # VibrateAnimation: Daten + CSS-Variablen
        tool = [f[5:] for f in fx if f.startswith('tool:')]
        # `ReadWithMe` (GUI: "read with me") is NO mouse tool — it belongs
        # to the language tools of Easiteach ("text to speech, cloze tool,
        # …, word wallet, read with me"). In the file it hangs on the TEXT
        # itself, there is no own icon; Easiteach shows one for it
        # button in its bar. From that came `data-tool="readwithme"`
        # -- a dead click. Now: mark the object as read-with-me text,
        # the button is built by the tool bar.
        liesmit = 'readwithme' in tool
        if liesmit:
            tool = [t for t in tool if t != 'readwithme']
            report.setdefault('_readwithme_pages', set()).add(report.get('_pi'))
        parts.extend(handler(o))
        # movement along the path: <animateMotion> WITHIN the object,
        # so the Z level / grab logic stays untouched (no wrapper).
        _bahn = motion_of(el, o)
        if _bahn:
            parts.append(_bahn)
        extra = o.zusatz          # Zeichner-eigene Datenattribute (Audio)
        if eff:
            extra += f' data-effect="{";".join(eff)}"'
        if z is not None:
            # Z level = position in the XML order. The format stores
            # NO own number -- the order of the page children IS the
            # stacking (Easiteach deliberately lets objects run on different
            # levels, even without touching: `a sample page` puts the
            # non-quadrilaterals BEHIND the cage, the quadrilaterals in front).
            extra += f' data-z="{z}"'
        if liesmit:
            extra += ' data-liesmit="1"'
        # BounceAnimation / RotateAnimation: run ONCE on click
        # (`AnimateOnClick="true"`, `RepeatBehavior Mode="Numbered"`). The duration
        # steht in <AnimationConfiguration AnimationTime="…">.
        for _k in el:
            if _k.tag in ('BounceAnimation', 'RotateAnimation'):
                _ms = 3000
                for _c in el:
                    if _c.tag == 'AnimationConfiguration':
                        _ms = int(num(_c.get('AnimationTime'), 3000))
                extra += (' data-bewegung="'
                          + ('rotate' if _k.tag == 'RotateAnimation' else 'bounce')
                          + f'" data-beweg-ms="{_ms}"')
                report['motion'] = report.get('motion', 0) + 1
                break
        if tool:
            extra += f' data-tool="{";".join(tool)}"'      # Werkzeug-Symbol
            # marker/fill colour: it stands in the TYPE NAME, not in the file.
            # Only add it if the icon carries the kind (not every tool
            # of a group should inherit the colour of another).
            for _roh in (b.get('Type') or '' for b in el.iter('Tool')):
                _r = _roh.lower()
                if _r in FILL_COLORS and 'data-fuellfarbe' not in extra:
                    extra += f' data-fuellfarbe="{FILL_COLORS[_r]}"'
                    report['fill_tool'] = report.get('fill_tool', 0) + 1
                elif _r in MARKER_COLORS and 'data-marke' not in extra:
                    extra += f' data-marke="{MARKER_COLORS[_r]}"'
                    report['marker_tool'] = report.get('marker_tool', 0) + 1
            if 'pen' in tool:
                # Pen colour follows the nib of the icon. No match -> no attribute,
                # then the converter default applies.
                # converter default stroke.
                _nib = nib_color(assets, el.findtext('Source'))
                if _nib:
                    extra += f' data-mine="{_nib}"'
                    report.setdefault('pen_colors', {})
                    report['pen_colors'][_nib] = (report['pen_colors']
                                                    .get(_nib, 0) + 1)
        # write the object Id along: the layer game (ObjectOrder) must be able to
        # address objects by their Id.
        if el.get('Id'):
            extra += f' data-oid="{el.get("Id")}"'
        # <ObjectOrder Target=...> on a text: click brings the associated
        # layer forward or sends it back.
        for b in el.findall('Behaviors'):
            for ordn in b:
                if ordn.tag == 'ObjectOrder' and ordn.get('Target'):
                    # Empty target (all zeros) = the object ITSELF -- the same
                    # convention as for ShowHide/EnableDisableEffect. Before,
                    # it counted as "unknown target" and was dropped;
                    # therefore the figure on page 3 of a sample file
                    # was not clickable: a click on a figure did not start
                    # the new arrangement.
                    _oziel = ordn.get('Target')
                    if _oziel == NULLGUID:
                        _oziel = el.get('Id')
                    if _oziel not in report.get('_page_id_map', ()):
                        # layer-game target on another page / no
                        # longer present (sample pages 5-8 -> group of
                        # page 3): the click would have nothing to fetch.
                        report['unknown_target'] = report.get('unknown_target', 0) + 1
                    else:
                        extra += f' data-schaltet="{_oziel}"'
                        # Order gives the direction: Forward = forwards,
                        # Bottom = backwards.
                        extra += (f' data-order="'
                                  f'{(ordn.get("Order") or "Forward").lower()}"')
                elif ordn.tag == 'ShowHide':
                    # <ShowHide> = click hides / shows again
                    #. Empty or null target =
                    # the object itself -- the same convention as for
                    # EnableDisableEffect. Start state from
                    # IsDefaultStartState (here True = visible). Hiding
                    # uses opacity:0, not visibility:hidden: only this way
                    # the object stays clickable and comes back.
                    target = ordn.get('Target') or ''
                    if target and target != NULLGUID and target not in report.get('_page_id_map', ()):
                        # target does not exist on THIS page (in one sample
                        # file pages 5-8 point at objects
                        # of page 3 or at long-deleted ids -- the
                        # pages were copied). No dead switch: only
                        # report, no data attribute.
                        report['unknown_target'] = report.get('unknown_target', 0) + 1
                    elif target and target != NULLGUID:
                        # FOREIGN target: the start state belongs to the TARGET, not
                        # to the switch (a sample file: the click on the eraser
                        # reveals the object). The target gets the class
                        # at render time from report['_showhide_start'].
                        extra += f' data-showhide-auf="{target}"'
                    else:
                        extra += ' data-showhide="1"'
                        # remember the start state for the self-toggle as well --
                        # otherwise resetDeck removes the class and the object
                        # is permanently visible afterwards.
                        _an = ordn.get('IsDefaultStartState') != 'False'
                        extra += f' data-shstart="{1 if _an else 0}"'
                        if not _an:
                            parts[0] = parts[0].replace('class="obj"',
                                                        'class="obj versteckt"', 1)
                    report['showhide'] = report.get('showhide', 0) + 1
                elif ordn.tag == 'NextPrevious':
                    # <NextPrevious IsNext="True"> = click turns a page forward
                    # ("next" sign in `a sample file`). No
                    # text is changed -- the sign is file content.
                    _weiter = (ordn.get('IsNext') or '').lower() != 'false'
                    extra += f' data-nav="{"next" if _weiter else "prev"}"'
                    report['nextprevious'] = report.get('nextprevious', 0) + 1
                elif ordn.tag == 'PlayAudio' and ordn.get('URL'):
                    # <PlayAudio URL="P:\\Musik\\..."> = click on THIS object
                    # plays the file (the XML has no trigger -- all
                    # behaviours are click actions, like ShowHide/effects).
                    # Default: embed if the file is reachable; otherwise
                    # the reference stays ("as if it were there").
                    # Schalter --audio-verweis = Original-Easiteach-Verhalten.
                    quelle = ordn.get('URL')
                    u = ''
                    if not report.get('_audio_link'):
                        gef = externes_audio(quelle, report)
                        if gef:
                            u = gef[0]
                            report.setdefault('_paudio_embedded', []).append(
                                (quelle, gef[1]))
                    if not u:
                        u = file_url(quelle)
                        if u:
                            report.setdefault('_paudio', []).append(quelle)
                    if u:
                        extra += f' data-paudio="{html.escape(u, quote=True)}"'
                elif (ordn.tag == 'Link' and (ordn.get('Type') or '') == 'Internal'
                      and (ordn.get('URL') or '').startswith('#')):
                    # <Link Type="Internal" URL="#<Page Id>"> = click on THIS
                    # object opens the named page (a sample file: info icon
                    # jumps to the neighbouring page with the solution cards, the
                    # arrow back again). Only targets that really exist in the
                    # file -- otherwise it is counted and reported instead of
                    # pointing nowhere.
                    target_pid = ordn.get('URL')[1:]
                    if target_pid in report.get('_page_ids', ()):
                        extra += f' data-goto="{target_pid}"'
                        report['page_link'] = report.get('page_link', 0) + 1
                    else:
                        report['unknown_link'] = report.get('unknown_link', 0) + 1
                elif ((ordn.tag == 'Link' and (ordn.get('Type') or '') == 'External')
                      and ordn.get('URL')):
                    # <Link Type="External" URL="http://..."> -> click opens
                    # the address in a new tab. The file
                    # stays usable offline; the link needs internet.
                    # (Here the node is called `ordn` -- with `b` the branch ran
                    # nowhere and the link was missing in the HTML.)
                    extra += f' data-ext="{esc(ordn.get("URL"))}"'
                    report['external_link'] = report.get('external_link', 0) + 1
        # state text = the SHORTEST control text of a target. That is detected
        # structurally (length), not via German words -- otherwise
        # the rule would be tied to one language.
        _kind = report.get('_switch_kind', {}).get(el.get('Id'))
        if _kind:
            extra += f' data-schaltet-art="{_kind}"'
        # switch for an effect (own or foreign)
        _sw = report.get('_switches', {}).get(el.get('Id'))
        if _sw:
            extra += f' data-effekt-auf="{_sw}"'
        # start state of the effect comes from the XML (EnableDisableEffect).
        _an = report.get('_effect_start', {}).get(el.get('Id'))
        if _an is not None and ('invert-colour' in fx or o.colors):
            extra += f' data-effektstart="{1 if _an else 0}"'
            if o.colors and _an:
                o.color_start = min(1, len(o.colors) - 1)
        if o.colors:
            extra += (f' data-farben="{";".join(o.colors)}"'
                      f' data-farbstart="{o.color_start}"'
                      f' data-farbindex="{o.color_start}"'
                      f' style="color:{o.colors[o.color_start]}"')
            report['profile'] = report.get('profile', 0) + 1
        _an = report.get('_effect_start', {}).get(el.get('Id'))
        if _an and 'invert-colour' in fx and not o.colors:
            parts[0] = parts[0].replace('class="obj"', 'class="obj invertiert"', 1)
        if _shziel is not None:
            # write the start state along: resetting the page must
            # restore it (used to be: everything visible).
            extra += f' data-shstart="{1 if _shziel else 0}"'
        # Invisible click hotspot (fill alpha 00, no stroke): in Easiteach
        # such an object is clickable ("a click on the eraser..."), in SVG
        # fill="none" would not be hittable -- pointer-events="all" makes the
        # geometry hit-testable independent of the fill.
        # In WPF a TRANSPARENT brush (Fill="#00FFFFFF") is hittable,
        # only a missing one (Fill=null) is not. In SVG `fill="none"` is not
        # hittable -- therefore every object with a click behaviour that
        # has no fill (or one with alpha 00) gets pointer-events="all".
        # Evidence: the speech bubbles in `a sample file` (Fill #00FFFFFF,
        # stroke 6 px black) -- without the rule only the 6 px frame was hit, a
        # click in the middle of the bubble fell through to the tree below
        # (measured: click 800,330 hit the tree image instead of the bubble).
        _fill_roh = (el.get('Fill') or '').strip()
        _fill_transparent = _fill_roh.upper().startswith('#00')
        if ((o.fill == 'none' and o.s_color == 'none') or _fill_transparent) \
                and any(k in extra for k in ('data-showhide', 'data-effect',
                                             'data-farben', 'data-schaltet',
                                             'data-goto', 'data-paudio',
                                             'data-nav', 'data-doc',
                                             'data-ext')):
            extra += ' pointer-events="all"'
            if _fill_transparent:
                # test mark: the fill WAS there, only transparent (WPF brush) --
                # the click must hit the whole area (not just the edge).
                extra += ' data-transparent="1"'
        if ve:
            extra += ve
            # do NOT append style properties twice: if a style
            # Attribut existiert (Farbfolge), hineinschreiben.
            if vs:
                if 'style="' in parts[0]:
                    parts[0] = parts[0].replace('style="', 'style="' + vs, 1)
                else:
                    extra += f' style="{vs}"'
        # transformation switch (only when on): the JS needs the object dimensions
        # and the XML rotation angle to place handles in page coordinates.
        # Brightness/Contrast: additive (out = in + B), measured against the
        # Easiteach-Vorschau (-0,1135 -> -30,5 Graustufen). Allgemein an
        # EVERY object with BrightnessContrastEffect, slope = Contrast.
        _bc = el.find('BrightnessContrastEffect')
        if _bc is not None:
            _b = num(_bc.get('Brightness'), 0.0)
            _c = num(_bc.get('Contrast'), 1.0)
            if abs(_b) > 1e-6 or abs(_c - 1.0) > 1e-6:
                o.report['_bc'] = o.report.get('_bc', 0) + 1
                _fid = f'bc{o.report["_bc"]}'
                parts.append(
                    f'<defs><filter id="{_fid}" '
                    'color-interpolation-filters="sRGB">'
                    '<feComponentTransfer>'
                    + ''.join(f'<feFunc{ch} type="linear" slope="{fmt(_c)}" '
                              f'intercept="{fmt(_b)}"/>' for ch in 'RGB')
                    + '</feComponentTransfer></filter></defs>')
                # The filter becomes switchable ONLY if the file puts an
                # EnableDisableEffect on this object (a sample file: the
                # cards start black, a click reveals, the next click covers
                # back again -- "toggle").
                # Without a switch it stays a static filter (a sample file).
                _an = report.get('_effect_start', {}).get(el.get('Id'))
                if _an is None:
                    extra += f' filter="url(#{_fid})"'
                else:
                    extra += (f' data-bc="url(#{_fid})"'
                              f' data-bcstart="{1 if _an else 0}"')
                    if _an:
                        # start state ON is also written as an attribute: this way
                        # the first render (and the geometry comparison without JS)
                        # shows the covered card.
                        extra += f' filter="url(#{_fid})"'
                    report['bc_switchable'] = report.get('bc_switchable', 0) + 1
        # Blur: sits directly on the object (a sample file, page 3 -- the
        # palm tree lies blurred behind the
        # figure, visible in the preview at the frayed leaf edges).
        # WPF computes with radius = 3 * sigma: measured on exactly this preview
        # (204x115 against the rendered tree, gaussian sigma tried out)
        # minimal error at 8.5 px -> 26.87 / 3 = 8.96 (error curve 8.5: 83.9
        # / 9: 85,0 / 12: 140,9 -- flach um 3). Also stdDeviation = Amount/3.
        _bl = el.find('BlurEffect')
        if _bl is not None:
            _amt = num(_bl.get('Amount'), 0.0)
            if _amt > 0:
                o.report['blur'] = o.report.get('blur', 0) + 1
                _fid = f'blur{o.report["blur"]}'
                # filter area larger than the object box, otherwise
                # SVG cuts off the fading blur at the box edge.
                parts.append(f'<defs><filter id="{_fid}" x="-25%" y="-25%" '
                             'width="150%" height="150%">'
                             f'<feGaussianBlur stdDeviation="{fmt(_amt / 3.0)}"/>'
                             '</filter></defs>')
                extra += f' data-blur="{fmt(_amt / 3.0)}" filter="url(#{_fid})"'
        if o.tag == 'Ruler':
            # The ruler moves itself (length/rotate) -- the data is
            # ALWAYS available, independent of the transformation switches.
            extra += (f' data-ruler="1" data-w="{fmt(o.w)}" data-h="{fmt(o.h)}"'
                      f' data-rot="{fmt(o.rot)}" data-x0="{fmt(RULER_X0)}"'
                      f' data-cm="{fmt(RULER_CM)}" data-gw="{fmt(RULER_GW)}"'
                      f' data-gr="{fmt(RULER_GR)}" data-px="{fmt(RULER_X0)}"'
                      f' data-py="{fmt(RULER_PY)}"')
        elif (report.get('transformation') or o.lock == 'AllowRotation'
              or o.tag in SIGN_TOOLS):
            # Tools always carry the dimensions: the rotation/scaling handles in
            # browsers need them (the protractor could
            # cannot be rotated).
            extra += (f' data-w="{fmt(o.w)}" data-h="{fmt(o.h)}"'
                      f' data-rot="{fmt(o.rot)}"')
        if extra:
            parts[0] = parts[0][:-1] + extra + '>'

    if o.text_html:
        et = el.find('ElementText')
        valign = (et.get('VerticalAlign') if et is not None else None) or 'Top'
        just = {'Center': 'center', 'Bottom': 'flex-end'}.get(valign, 'flex-start')
        tx, ty, tw, th = o.text_box
        parts.append(
            f'<foreignObject x="{fmt(tx)}" y="{fmt(ty)}" width="{fmt(tw)}" height="{fmt(th)}">'
            f'<div class="etext" xmlns="http://www.w3.org/1999/xhtml"'
            + (' data-fixed="1"' if o.full_box else '') +
            f'style="width:100%;height:100%;{o.pad_css}box-sizing:border-box;display:flex;'
            f'flex-direction:column;justify-content:{just};overflow:hidden;'
            f'font-family:Arial,Helvetica,sans-serif;font-size:24px;line-height:1.25;">'
            f'<div style="{"flex:1 1 auto" if o.full_box else "flex:0 0 auto"}">'
            f'{o.text_html}</div></div></foreignObject>')

    parts.append('</g>')
    return ''.join(parts)


# ================================================================== document
def convert(path, outdir, inline=True, profile=None, notes=False, eraser='auto', widget_bar=False,
            transformation=False, tts_lang=None, audio_link=False,
            lang=None):
    # lang: one of UI_LANGUAGES or None. None keeps the original behaviour --
    # the built file takes the UI language from the browser that opens it.
    if lang is not None and lang not in UI_LANGUAGES:
        raise ValueError(f'unsupported language {lang!r}, '
                         f'expected one of {UI_LANGUAGES}')
    zf = EtngZip(path)
    # The lessons of the random generators sit as XML NEXT TO the .swf in the
    # selben Archiv (`resources/<GUID>/data/<sprache>/Game_*.xml`). _zufall
    # reads them via this handle; once per library, then cached.
    global ZF_ZIP
    ZF_ZIP = zf
    ZF_BIB.clear()
    root = ET.fromstring(zf.read('content.xml'))
    assets = Assets(zf, inline)
    report = {'unsupported': set(), 'missing_images': [], 'pages': 0,
              'counts': {}, 'locks': {}, 'effects': {}, 'version': root.get('Version')}
    profile = profile or {}
    # transformation switch: ONLY when on does element_svg emit the
    # object dimensions/rotation angle (data-w/data-h/data-rot) the handles need.
    # background: <Easiteach Color> applies to the document, <Page Color>
    # (first real values in `a sample file`: blue/yellow) to the single
    # page -- the page colour takes precedence.
    doc_color = wpf_color(root.get('Color')) if root.get('Color') else '#fff'
    report['transformation'] = transformation
    # audio references (<PlayAudio>): default embed if the file
    # is reachable; --audio-link = original Easiteach behaviour (only
    # link them). The search runs next to the .etng -- so remember its folder.
    report['_audio_link'] = audio_link
    report['_base'] = os.path.dirname(os.path.abspath(path))
    # Know all page ids BEFORE rendering: <Link Type="Internal"
    # URL="#<Page Id>"> only becomes a page reference if the target
    # really exists (otherwise counter + report, no dead jump).
    report['_page_ids'] = {p.get('Id') for p in root.iter('Page')}
    report['widget_bar'] = widget_bar

    pages_html = []
    for pi, page in enumerate(root.iter('Page'), 1):
        size = page.find('Size')
        W = num(size.findtext('Width'), 1024) if size is not None else 1024
        H = num(size.findtext('Height'), 576) if size is not None else 576
        by_id = {e.get('Id'): e for e in page.iter() if e.get('Id')}
        # Which object ids exist on THIS page? A target missing here
        # is a dead reference (copied pages often point at objects of the
        # source page) -- it is reported instead of emitted as a switch.
        report['_page_id_map'] = set(by_id)
        # absolute page position of all objects: Left/Top of group children is
        # GROUP-LOCAL. For derivations (tile size of the NumberGrid) one needs
        # the sum of the parent offsets -- otherwise everything sits offset by
        # Gruppenversatz daneben.
        _abs = {}
        _box = {}
        def _walk(_el, _ax, _ay):
            for _c in _el:
                if not isinstance(_c.tag, str):
                    continue
                _x = _ax + num(_c.get('Left'))
                _y = _ay + num(_c.get('Top'))
                if _c.get('Id'):
                    _abs[_c.get('Id')] = (_x, _y)
                    _box[_c.get('Id')] = (_x, _y, num(_c.get('Width')),
                                          num(_c.get('Height')))
                _walk(_c, _x, _y)
        _walk(page, 0.0, 0.0)
        report['_abs'] = _abs
        report['_box'] = _box
        # collect all page objects RECURSIVELY: labels/tables often lie in
        # groups in real files, not as direct page children.
        page_els = [e for e in page.iter() if isinstance(e.tag, str)]
        # collect control texts per ObjectOrder target: per target the shortest
        # text is the state display, the longer ones are names ("... on").
        # rule from the LAYOUT: several control texts belong to one target; the
        # left one switches on, the right one off (that is how Easiteach sets it up).
        # No text content is changed by this.
        _ctrl = {}
        for e in page.iter():
            for b in e.findall('Behaviors'):
                for x in b:
                    if x.tag == 'ObjectOrder' and x.get('Target'):
                        _ctrl.setdefault(x.get('Target'), []).append(
                            (num(e.get('Left')), e.get('Id')))
        _kind = {}
        for tgt, lst in _ctrl.items():
            if len(lst) >= 2:
                lst.sort()
                _kind[lst[0][1]] = 'ein'
                _kind[lst[-1][1]] = 'aus'
        report['_switch_kind'] = _kind
        # Effekt-Schalter einsammeln: welches Objekt schaltet welchen Effekt,
        # and in which state the effect starts.
        _NULL = NULLGUID
        _sw, _start = {}, {}
        for e in page.iter():
            eid = e.get('Id')
            for b in e.findall('Behaviors'):
                for x in b:
                    if x.tag == 'EnableDisableEffect':
                        tgt = x.get('Target') or ''
                        if not tgt or tgt == _NULL:
                            tgt = eid
                        _sw[eid] = tgt
                        _start[tgt] = (x.get('IsDefaultStartState') == 'True')
        # InvertColourEffect WITHOUT EnableDisableEffect: there is no switch,
        # so no start value either -- the effect stays on and the
        # object starts INVERTED. Proven on the original preview of
        # a sample file: title and control lines have foreground orange
        # (#F39223) but are rendered blue; every
        # EnableDisableEffect is missing there. ENABLE takes precedence (setdefault), even if a
        # foreign switch (target) already carried the value.
        for e in page.iter():
            if not isinstance(e.tag, str) or not e.get('Id'):
                continue
            fx = effects_of(e)
            if 'invert-colour' in fx and not any(f.startswith('effect:') for f in fx):
                _start.setdefault(e.get('Id'), True)
        report['_switches'], report['_effect_start'] = _sw, _start
        # ShowHide with a FOREIGN target (a sample file): the click on the hotspot
        # shows another object. Its start state stands on the behaviour
        # (IsDefaultStartState) -- on the SWITCH, not on the target. The
        # stored `Opacity="0"` of the target is exactly this hidden
        # state; it must not end up as a rigid attribute in the HTML, otherwise
        # the object would stay invisible after the click too.
        _sh_start = {}
        for e in page.iter():
            for b in e.findall('Behaviors'):
                for x in b:
                    if x.tag != 'ShowHide':
                        continue
                    tgt = x.get('Target') or ''
                    if tgt and tgt != _NULL and tgt in by_id:
                        _sh_start[tgt] = (x.get('IsDefaultStartState') == 'True')
        report['_showhide_start'] = _sh_start
        # targets of <EnableDisableEffect> with a FOREIGN target: with a
        # PIXEL effect the effect is baked into the image and cannot
        # switch per CSS -- there the image is swapped on click.
        _eff_ziele = set()
        for e in page.iter():
            for b in e.findall('Behaviors'):
                for x in b:
                    if x.tag == 'EnableDisableEffect':
                        tgt = x.get('Target') or ''
                        if tgt and tgt != _NULL and tgt in by_id:
                            _eff_ziele.add(tgt)
        report['_effect_targets'] = _eff_ziele
        # The layer id must be known BEFORE rendering -- the renderer of the
        # XrayWidget needs it for the <use> reference.
        # Separate the X-ray layers BY NAME. `Planet Earth` brings
        # four: Normal (visible), Top, Middle, Bottom -- before, everything was put in
        # ONE group, so the layers could no longer be separated
        # (the file's own instructions say: "The labels are on the bottom x-ray
        # layer"). Order = order of first appearance in the XML (that
        # is the stacking of the format), not alphabetical.
        layers = {}          # Name -> [Elemente]
        for el in page:
            if not isinstance(el.tag, str):
                continue
            name = el.get('VisionLayerValue') or 'Normal'
            if name != 'Normal':
                layers.setdefault(name, []).append(el)
        hat_xray = bool(layers)
        # buttons on the device only with MORE THAN TWO layers
        # Buttons under the ring as in the original -- but only once a file
        # really has more than two
        # layers. otherwise as before"). With one or two layers
        # the previous behaviour stays: everything in ONE group, no
        # buttons (files with one layer exist: x-ray and sample files).
        if hat_xray and len(layers) > 2:
            report['_xray_id'] = None
            report['_xray_layers'] = [
                (name, f'xray{pi}l{k}')
                for k, name in enumerate(layers, 1)]
            # render the layer content BEFOREHAND and later write it DIRECTLY into the device
            # -- not into <defs> and fetched via <use>: Chrome
            # does NOT render a <foreignObject> in a <use> clone (measured
            # in an isolated test: rect and <text> arrive, the HTML text
            # is missing). Exactly on that hung the four labels of the
            # Bottom-Schicht (crust/mantle/core/inner core).
            report['_xray_content'] = [
                (name, sid, ''.join(
                    element_svg(el, assets, report, by_id, page_els, profile)
                    for el in layers[name]))
                for name, sid in report['_xray_layers']]
        elif hat_xray:
            report['_xray_id'] = f'xray{pi}'
            report.pop('_xray_layers', None)
        else:
            report.pop('_xray_id', None)
            report.pop('_xray_layers', None)
            report.pop('_xray_content', None)
        # What can this page do? (the bar tools depend on it.)
        # handwriting = ONLY `Drawing` with PenType != Distometer. The four
        # card pens (`CreativePen` River/Rail/Road/DualCarriageRoad) are
        # NO handwriting -- they counted before and produced on
        # page 1 of the one sample template a pen button although there are only
        # measuring lines and card pens exist.
        # the reason for the pen are ONLY real handwriting strokes:
        # `Drawing` with PenType "" or "Normal". Highlighter does NOT count
        # Highlighter does NOT count, nor does Distometer; card pens
        # count as pens.
        # (CreativePen) either.
        _hat_strich = any(el.tag == 'Drawing'
                          and (el.get('PenType') or 'Normal') == 'Normal'
                          for el in page if isinstance(el.tag, str))
        _hat_dist = any((el.get('PenType') or '') == 'Distometer'
                        for el in page if isinstance(el.tag, str))
        # drawing tool on the page (ruler, set square, protractor,
        # calliper, compass)? Then a pen MUST be offered -- without
        # a pen the tool cannot be used and the eraser is missing
        # Where there is a drawing tool a pen must be offered, and where
        # there is a pen the
        # radiergummi sein").
        _hat_zeich = any(el.tag in SIGN_TOOLS or el.tag == 'Ruler'
                         for el in page if isinstance(el.tag, str))
        report.setdefault('_page_tools', {})[pi] = {'pen': _hat_strich,
                                                     'dist': _hat_dist,
                                                     'zeich': _hat_zeich}
        body, tools, xray, hintergrund = [], [], [], []
        # page size for renderers that have no geometry of their own
        # (`BackgroundImage` in Format 1.0).
        report['_page_wh'] = (W, H)
        # the numbers of a number line stand in the file as their own <Label>.
        # They are skipped while drawing; the line writes them
        # itself (size/position measured).
        _nr = set()
        for _el in page:
            if isinstance(_el.tag, str) and _el.tag == 'NumberLine':
                for _c in _el.findall('Children'):
                    if (_c.text or '').strip():
                        _nr.add(_c.text.strip())
        report['_nr_ids'] = _nr
        # page scale: `<ScalingFactor Factor="…" Units="…"/>` applies PER
        # PAGE and is the scale of the Distometer lines (measured: 95.58 px
        # x 31.3870596 = 3000 gzm). Sits in the HTML on the `.page` element so that the
        # JavaScript can recompute value changes per page.
        _sf = page.find('ScalingFactor')
        faktor = num(_sf.get('Factor'), 1.0) if _sf is not None else 1.0
        unit = (_sf.get('Units') or '') if _sf is not None else ''
        report['_factor'] = (faktor, unit)
        # word bank (`<WordWallet>`): the words the teacher put into the
        # wallet. In the format WITHOUT geometry -- so NO
        # page content (it is not visible in the page preview). Until
        # Without this rule it silently vanished; now it is recorded, in the
        # reported and noted on the page (`data-wortbank`).
        _ww = [(w.get('Text') or '').strip() for w in page.iter('Word')]
        _ww = [w for w in _ww if w]
        if _ww:
            report.setdefault('wortbank', {})[pi] = _ww
        # cloze: consecutive underscores in the text ("_____").
        # The format has no gap element of its own -- the gap IS text.
        _gaps = sum(len(re.findall(r'_{3,}', c.text or ''))
                       for c in page.iter('Content'))
        if _gaps:
            report.setdefault('luecken', {})[pi] = _gaps
        report['_pi'] = pi
        # cloze only if a word bank AND gaps exist and the
        # count matches -- the format itself knows no gap element,
        # the binding "word belongs in gap" follows from the set alone.
        TEXT_GAPS['aktiv'] = bool(_ww) and _gaps == len(_ww)
        TEXT_GAPS['i'] = 0
        report['_cloze'] = TEXT_GAPS['aktiv']
        # all gaps EQUALLY wide: width = longest word + slack, so
        # the word length gives nothing away.
        _gap_em = max([len(w) for w in _ww] + [5]) * 0.62
        if TEXT_GAPS['aktiv']:
            report.setdefault('cloze_pages', set()).add(pi)
        for zi, el in enumerate(page):
            if el.tag in ('Size', 'ScalingFactor', 'Notes', 'WordWallet', 'Clipboard',
                          'Behaviors'):
                continue
            report['counts'][el.tag] = report['counts'].get(el.tag, 0) + 1
            lock = el.get('LockStateValue') or el.get('LockState') or 'Lock'
            report['locks'].setdefault(pi, {}).setdefault(lock, 0)
            report['locks'][pi][lock] += 1
            # X-ray layer: VisionLayerValue names the visibility level.
            # "Normal" = visible, everything else ("Top", "Xray1"...) is a
            # X-ray view layer -- invisible in the normal state, visible only in the
            # X-ray device (help text: "send objects into an
            # x-ray view layer, 3 are available").
            if (el.get('VisionLayerValue') or 'Normal') != 'Normal':
                xray.append(el)
                report['xray_objects'] = report.get('xray_objects', 0) + 1
                report['xray_layers'] = max(report.get('xray_layers', 0),
                                               len(layers))
                continue
            markup = element_svg(el, assets, report, by_id, page_els, profile, z=zi)
            # page background (frame template) ALWAYS to the very bottom: in
            # format 1.0 `<BackgroundImage>` is the last child of the page,
            # in drawing order it would otherwise cover all objects.
            if el.tag == 'BackgroundImage':
                hintergrund.append(markup)
                continue
            # insert tool icons last: they must lie above the
            # handwriting level, otherwise the pen could no longer be
            # switch off.
            (tools if 'data-tool=' in markup else body).append(markup)
        # notes are optional (--notes): they often refer to the
        # operation of Easiteach and no longer fit the HTML.
        _note = notes_text(page.findtext('Notes')) if notes else ''
        report['_notes'] = report.get('_notes', False) or bool(_note)
        # X-ray layer: ONCE into <defs>, shown in the device via <use>.
        # A clone of the device (JS) rewrites the references to its own ids.
        xray_defs = ''
        if xray:
            def _layer_inhalt(els):
                return ''.join(element_svg(el, assets, report, by_id, page_els,
                                           profile)
                               for el in els)
            if report.get('_xray_layers'):
                # multi-layer case: the content stands in the device (see above,
                # foreignObject in <use> does not render) -- no <defs>.
                xray_defs = ''
            else:
                # one layer (or two): as before everything in ONE group
                xray_defs = (f'<defs><g id="xray{pi}">{_layer_inhalt(xray)}'
                             '</g></defs>')
        # embed images that occur several times on this page only once:
        # <defs> with one <symbol> per image, only <use> in the page content.
        defs = assets.defs_markup() + xray_defs
        assets.used.clear()
        pfarbe = (wpf_color(page.get('Color')) if page.get('Color')
                  else doc_color)
        if page.get('Color'):
            report['page_colors'] = report.get('page_colors', 0) + 1
        # page area as a rectangle UNDER all objects: the page colour belongs
        # to the page (Easiteach colours per page), not to the document.
        area = (f'<rect class="pflaeche" x="0" y="0" width="{W:g}" '
                   f'height="{H:g}" fill="{pfarbe}"/>')
        _wbattr = (f' data-wortbank="{esc(chr(124).join(_ww))}"' if _ww else '')
        _lmattr = (' data-liesmit="1"'
                   if pi in report.get('_readwithme_pages', ()) else '')
        _stil = (f' style="--lueckebreite:{_gap_em:.2f}em"'
                 if TEXT_GAPS['aktiv'] else '')
        pages_html.append(
            f'<section class="page" data-page="{pi}" '
            f'data-pid="{page.get("Id") or ""}" '
            f'data-faktor="{faktor:g}" data-einheit="{esc(unit)}"'
            f'{_wbattr}{_lmattr}{_stil}>\n'
            f'<svg xmlns="{SVGNS}" viewBox="0 0 {W:g} {H:g}" '
            f'style="aspect-ratio:{W:g}/{H:g}">{defs}{area}'
            f'{"".join(hintergrund)}{"".join(body)}'
            f'<g class="oben"></g><g class="ink"></g>{"".join(tools)}</svg>'
            + (f'<aside class="notizen" data-page="{pi}" hidden><h3>Notizen</h3>'
               f'<pre>{esc(_note)}</pre></aside>' if _note else '')
            + '</section>')
        report['pages'] += 1

    report['symbol_counts'] = len(assets.ids)
    notes_btn = ('<button data-cmd="notes" data-i18n="notizen">Notizen</button>'
                  if report.get('_notes')
                 else '')
    # eraser: part of the GUI in Easiteach, needed in HTML only if there is
    # handwriting. auto = yes if the file brings a pen tool;
    # never is meant for embedding in board software that erases itself.
    # Tools are offered PER PAGE: the icons must match the page, not
    # the file.
    # are shown"), according to the rules:
    # * pen strokes on the page -> pen
    # * measuring lines on the page -> Distometer pen (red)
    # * either of the two -> presentation + eraser
    # Before, everything hung on the FILE ('data-tool="pen"' or some
    # distlabel) -- a page without strokes still got the pen.
    hat_pen = 'data-tool="pen"' in ''.join(pages_html)
    wt = report.get('_page_tools') or {}
    pages_pen = [str(p) for p, v in wt.items() if v.get('pen')]
    # pages with a drawing tool get the pen as well (see above).
    pages_pen = sorted(set(pages_pen)
                        | {str(p) for p, v in wt.items() if v.get('zeich')}, key=int)
    report['drawing_tool'] = sorted({k for k, v in wt.items() if v.get('zeich')})
    pages_dist = [str(p) for p, v in wt.items() if v.get('dist')]
    pages_beide = sorted(set(pages_pen) | set(pages_dist), key=int)
    hat_dist = bool(pages_dist)
    report['distometer_tools'] = hat_dist
    eraser = ((eraser == 'always')
                or (eraser == 'auto'
                    and (hat_pen or bool(pages_pen) or hat_dist)))
    # writing colour for the pen icon: the nib from the file, otherwise blue
    # (a red pen that wrote blue would be wrong).
    _nib = re.search(r'data-mine="(#[0-9a-fA-F]{6})"', ''.join(pages_html))
    pen_color = _nib.group(1) if _nib else '#1F5FBF'
    _pen_svg = PEN_SVG.replace('#d40000', pen_color)
    dist_btns = ''
    if pages_beide:
        if pages_pen:
            dist_btns += ('<button data-cmd="pen" data-seiten="'
                          + ','.join(pages_pen) + '" title="Stift">'
                          '<span class="stift-ico">' + _pen_svg + '</span>'
                          '<span data-i18n="stift">Stift</span></button>')
        if pages_dist:
            dist_btns += ('<button data-cmd="dist" data-seiten="'
                          + ','.join(pages_dist) + '" title="Distometer">'
                          '<span class="stift-ico">' + DIST_SVG + '</span>'
                          '<span data-i18n="distometer">Distometer</span></button>')
        dist_btns += ('<button data-cmd="play" data-seiten="'
                      + ','.join(pages_beide) + '" data-i18n="praesentation">'
                      'Pr\u00e4sentation</button>')
    report['eraser'] = eraser
    # "read with me" (ReadWithMe): button bottom centre as soon as any text
    # of the file carries the tool. Latching --
    # a second click or another mouse tool switches it off.
    pages_lm = sorted(report.get('_readwithme_pages') or (), key=int)
    lm_btn = ('<button data-cmd="read" data-seiten="'
              + ','.join(str(p) for p in pages_lm)
              + '" data-i18n="liesmit">Lies mit mir</button>' if pages_lm else '')
    report['readwithme_tools'] = bool(pages_lm)
    # word bank (WordWallet): button bottom centre, only for pages with a word bank.
    pages_wb = sorted(report.get('cloze_pages') or (), key=int)
    wb_btn = ('<button data-cmd="wortbank" data-seiten="'
              + ','.join(str(p) for p in pages_wb)
              + '" data-i18n="wortbank">Wortbank</button>' if pages_wb else '')
    report['word_bank_tools'] = bool(pages_wb)
    # The window itself: movable rectangle, content built by the JavaScript from
    # `data-wortbank` of the page (order is shuffled on opening).
    wb_box = ('' if not pages_wb else
              '<div id="wortbank" class="wb" hidden data-seiten="'
              + ','.join(str(p) for p in pages_wb) + '">'
              '<div class="wb-kopf"><span data-i18n="wortbank">Wortbank</span>'
              '<button class="wb-zu" type="button" aria-label="schliessen">'
              '\u00d7</button></div>'
              '<div class="wb-inhalt"></div></div>')
    report['word_bank_box'] = bool(wb_box)
    eraser_btn = ('<button data-cmd="erase" data-seiten="%s" '
                  'data-i18n="radierer">Radierer</button>' % ','.join(pages_beide)
                  if (eraser and pages_beide) else '')
    # TTS language choice: GUI replacement like the eraser --
    # only if the file brings a TextToSpeechMode tool. The choice
    # stands in the file content (element at the bottom of the bar); the memory
    # lives in the browser (localStorage), the file stays ONE passable-on
    # file -- on another PC the preset data-tts-lang applies again.
    hat_tts = 'data-tool="tts"' in ''.join(pages_html)
    report['tts'] = hat_tts
    tts_choice = ('<span class="tts-wahl"><span data-i18n="stimme">Stimme</span> '
                '<select data-tts-wahl aria-label="TTS-Stimme"></select></span>'
                if hat_tts else '')
    # Document background colour: <Easiteach Color="#AARRGGBB">. Proven on
    # a sample file: Color=#FF000000 -> the black margins next to the book image in
    # the Easiteach previews; all other files so far #FFFFFFFF = white.
    # A page MAY additionally carry its own colour (<Page Color>,
    # a sample file page 2 blue / page 3 yellow) -- it sits as a rectangle in
    # of the page itself, here the document background stays as margin.
    _seitenfarbe = doc_color
    # audio: one MP3 per source as an <audio> element, the widget refers via
    # id (data URL -- the file stays ONE file).
    audio_tags = ''.join(
        f'<audio id="{aid}" preload="auto" src="{u}"'
        + (' loop' if loop else '') + '></audio>'
        for aid, (u, loop) in report.get('_audio_data', {}).items())
    # stopwatch alarm tones: ONE set per document (not per widget), as
    # base64 in <script type="text/plain"> -- the HTML stays ONE file and
    # runs offline. Only if a stopwatch occurs (`_sutoene`).
    # ALL four sounds as soon as a stopwatch occurs: the dialog lets
    # any of the tone kinds be chosen, even if the file currently has another
    # one stored.
    sutoene = (''.join(f'<script type="text/plain" data-suton="{k}">'
                       f'{_su_tone_b64(k)}</script>'
                       for k in SU_TONARTEN if k != 'none')
               if report.get('_su_tones') else '')
    # document objects: the file (e.g. a PDF worksheet) sits base64 in
    # ONE <script type="text/plain"> -- the click builds a blob URL from it.
    # The content is base64, so it cannot inject markup.
    dok_tags = ''.join(
        f'<script type="text/plain" id="{did}" data-mime="{esc(mime)}" '
        f'data-name="{esc(name)}">{b64}</script>'
        for did, (mime, name, b64) in report.get('_documents', {}).items())
    doc = (TEMPLATE
           .replace('__TITLE__', esc(os.path.basename(path)))
           .replace('__VERSION__', VERSION)
           # Pinned UI language (--lang): empty = follow the browser at run
           # time. The static <html lang> can only be a starting value -- the
           # browser language is unknown at build time, so the script corrects
           # it on load (`document.documentElement.lang=uiSprache`).
           .replace('__HTML_LANG__', lang or 'en')
           .replace('__UI_LANG__', lang or '')
           .replace('__SEITENFARBE__', _seitenfarbe)
           .replace('__NOTESBTN__', notes_btn)
           .replace('__DISTBTN__', dist_btns)
           .replace('__ERASERBTN__', eraser_btn)
           .replace('__TTSWAHL__', tts_choice)
           .replace('__LMBTN__', lm_btn)
           .replace('__WBBTN__', wb_btn)
           .replace('__WBBOX__', wb_box)
           # Page buttons ONLY with several pages (to the
           # single-page file `Taschenlampe`: a page number is shown even though
           # there is only one page. That is unnecessary:
           # page numbers only above 1. With ONE page there is
           # nothing to jump to -- "lock"/"fullscreen" stay in the bar.
           .replace('__NAV__', ''.join(f'<button data-goto="{i}">{i}</button>'
                                       for i in range(1, report['pages'] + 1))
                    if report['pages'] > 1 else '')
           .replace('__AUDIO__', audio_tags)
           .replace('__SUTOENE__', sutoene)
           .replace('__DOKUMENTE__', dok_tags)
           # random generators: the lessons of the libraries used in the document
           # libraries, ONCE per GUID (otherwise the same block 25 times).
           # content in all languages the file brings -- the
           # choice is made by the browser (navigator.language), GUI stays
           # de/en/fr/es.
           # As `<script type="application/json">` and NOT as `<script>`:
           # test_interaktion/test_modi fetch with
           # `re.search(r'<script>.*?</script>')` the FIRST script of the file
           # as the page JS -- with a bare <script> they delivered the
           # data block instead of the program (18 failures "freely
           # movable", test_modi crashed).
           .replace('__ZFLEK__',
                    ('<script type="application/json" id="zf-bib">'
                     + json.dumps({g: b['sprachen'] for g, b in ZF_BIB.items()
                                   if b['sprachen']}, ensure_ascii=False)
                     .replace('</', '<\\/')
                     + '</script>') if any(b['sprachen'] for b in ZF_BIB.values())
                    else '')
           .replace('__PAGES__', '\n'.join(pages_html))
           .replace('__MPMENU__',
                    ('<script type="application/json" id="mp-menu">'
                     + json.dumps({g: b for g, b in MP_MENU.items() if b},
                                  ensure_ascii=False).replace('</', '<\\/')
                     + '</script>') if any(MP_MENU.values()) else '')
           .replace('__KOEPER__',
                    f'data-transformation="{int(transformation)}"'
                    # TTS language is a SETTING of the file (as in
                    # Easiteach the program setting on the board PC) -- the
                    # text code does NOT decide that (xml:lang = GUI language).
                    + (f' data-tts-lang="{esc(tts_lang)}"' if tts_lang else '')))

    os.makedirs(outdir, exist_ok=True)
    with open(os.path.join(outdir, 'index.html'), 'w', encoding='utf-8') as f:
        f.write(doc)
    if not inline:
        os.makedirs(os.path.join(outdir, 'assets'), exist_ok=True)
        for name, data in assets.out.items():
            with open(os.path.join(outdir, 'assets', name), 'wb') as f:
                f.write(data)
    zf.close()
    return report


# state of the converter software. Stands in EVERY built file as
# <meta name="etng2html"> in the head -- so on the delivered piece one can
# read which build a file contains. Bump it on every build with
# changes.
# Languages the interface is translated into (the tables I18N/ZF_I18N in the
# page script). `--lang` may pin one of them; without it the browser decides.
UI_LANGUAGES = ('de', 'en', 'fr', 'es')

VERSION = 'v1.45'

TEMPLATE = """<!DOCTYPE html>
<html lang="__HTML_LANG__"><head><meta charset="utf-8">
<meta name="etng2html" content="__VERSION__">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>__TITLE__</title>
<style>
 html,body{margin:0;background:#222;color:#eee;font-family:system-ui,sans-serif}
 #nav{position:fixed;bottom:0;left:0;right:0;padding:8px;background:#000a;
      display:flex;gap:6px;justify-content:center;z-index:10;flex-wrap:wrap}
 #nav button{padding:6px 12px;border:1px solid #666;background:#111;color:#eee;
             border-radius:4px;cursor:pointer}
 #nav button:hover{background:#333}
 /* the page surface is drawn by the SVG itself (<Page Color> / document
    colour), the frame stays transparent -- otherwise white stripes showed
    left and right in the single-page view */
 .page{margin:0 auto;background:transparent}
 .page svg{display:block;width:100%;height:100%;touch-action:none;user-select:none}
 .page{display:none}
 /* The page box owns the height; the SVG fills it. Without a height on the
    box, height:100% on the SVG would fall back to auto. */
 /* The box is a flex container; the SVG keeps its own aspect ratio via
    width/height:auto and is limited by max-*. That way element and page have
    the SAME ratio and there is no letterbox -- with a letterbox, objects that
    deliberately stick out of the page would appear in the empty margin. */
 .page.active{display:flex;align-items:center;justify-content:center;
   height:calc(100vh - var(--navh,56px));
   height:calc(100dvh - var(--navh,56px))}
 /* single-page view: the page is scaled to fit completely (width AND height
    limit) and to fill the screen; preserveAspectRatio "xMidYMid meet"
    prevents clipping */
 .page.active svg{width:auto;height:auto;max-width:100%;max-height:100%;
   margin:0 auto;display:block}
 /* click effect from the XML: InvertColourEffect */
 g.invertiert{filter:invert(1)}
/* BounceAnimation / RotateAnimation: via CSS `translate`/`rotate`, NOT via
   `transform` -- the object carries its position in a transform attribute. */
 @keyframes huepfen{0%,100%{translate:0 0}50%{translate:0 -18%}}
 @keyframes drehen{from{rotate:0deg}to{rotate:360deg}}
 g.bewegt-huepfen{animation:huepfen var(--anim-ms,3000ms) ease-in-out 1}
 g.bewegt-drehen{animation:drehen var(--anim-ms,3000ms) linear 1}
 /* <ShowHide> from the XML: hidden = opacity 0, NOT visibility:hidden -- only
    then the object stays clickable and can come back. */
 g.versteckt{opacity:0 !important}
 /* A HIDDEN object without a click effect of its own must not swallow clicks
    (the invisible 48 px stroke of a red X caught every click on the hand).
    Switches stay hit-testable so they can be switched back. */
 g.versteckt:not([data-showhide]):not([data-showhide-auf]):not([data-effect]):not([data-goto]):not([data-nav]):not([data-doc]):not([data-paudio]):not([data-schaltet]):not([data-farben]){pointer-events:none}
/* PictureReveal: cover over the page image */
.pz-t{cursor:pointer}
.pz-bar{width:100%;height:100%;box-sizing:border-box;background:#1b1f27;
  color:#fff;font:10px/1.3 Arial,Helvetica,sans-serif;display:flex;
  flex-direction:column;gap:3px;padding:4px 5px;user-select:none;overflow:hidden}
.pz-label{white-space:nowrap;overflow:hidden}
.pz-row{display:flex;gap:3px;align-items:center}
/* narrow widgets (244 px): selects may shrink but keep their start, the
   buttons stay complete */
.pz-row select{font-size:10px;min-width:40px;flex:0 1 auto}
.pz-row button{font-size:10px;background:#39404f;color:#fff;
  border:1px solid #565f74;border-radius:3px;cursor:pointer;
  padding:1px 5px;white-space:nowrap;flex:0 0 auto}
.pz-row button.acc{background:#4a54c9;border-color:#6a74e0}
.pz-row button:hover{filter:brightness(1.2)}
 /* vibration: cycle = AnimationTime out + AutoReverse back; amplitude from
    <Points> via CSS variables */
 @keyframes wackeln{0%{translate:0 0}50%{translate:var(--vib-x,0) var(--vib-y,0)}100%{translate:0 0}}
 /* tool icons (pen / presentation mode) */
 [data-tool]{cursor:pointer}
 /* audio widget: the bar is the seek bar (click / drag) */
 .aw-bar{cursor:pointer}
 /* x-ray layer buttons on the device (more than two layers): the active disc
    is brighter and has a ring */
 .xrayknopf{cursor:pointer}
 /* `circle`, NOT `circle:first-child`: a <title> to the layer name comes
    first inside the button */
 .xrayknopf:hover circle{fill:#3d9be0}
 .xrayknopf.aktiv circle{fill:#1F7AC0;stroke:#ffffff;stroke-width:2}
 /* ---------- Stoppuhr (TimerWidget.swf, v1.06) -----------------------
    The clock itself is SVG and sits at the reference scale 465 x 357 (see
    _stoppuhr in the converter); the dialogs are HTML inside the foreignObject
    INSIDE the same scaling, so their px numbers may be the units of the
    drawing. */
 .su .su-taste{cursor:pointer}
 .su .su-taste:hover{filter:brightness(1.07)}
 .su .su-taste:focus{outline:none}
 .su-taste:focus-visible circle,.su-taste:focus-visible rect{
   stroke:#1F7AC0;stroke-width:2}
 .su-dlg,.su-meld{width:100%;height:100%;box-sizing:border-box;
   display:flex;flex-direction:column;background:#2B2A31;color:#E9E7EF;
   font-family:"Segoe UI",Arial,Helvetica,sans-serif;font-size:13px;
   border:1px solid #14141A;border-radius:3px;
   box-shadow:3px 3px 12px #0007}
 .su-dlgtitel{flex:0 0 auto;height:26px;line-height:26px;text-align:center;
   font-weight:700;font-size:14px;background:#302F38;
   border-bottom:1px solid #45434F}
 .su-dlgbody{flex:1 1 auto;margin:5px;padding:6px 10px;background:#35333D;
   border-radius:2px;display:flex;flex-direction:column;gap:4px;
   overflow:hidden}
 .su-hinweis{font-weight:700;color:#F1EFF5}
 .su-hinweis.su-klein{font-weight:400;color:#D9D7E1;margin-top:3px}
 .su-sel,.su-text,.su-sp input{background:#F5F5F7;color:#1D1D24;
   border:1px solid #9AA0AB;border-radius:11px;padding:2px 7px;
   font-size:13px;font-family:inherit;box-sizing:border-box}
 .su-sel{width:186px}
 .su-text{width:100%}
 .su-radios{display:flex;gap:16px;align-items:center}
 .su-radios label,.su-haken{display:flex;gap:6px;align-items:center;
   font-weight:700}
 .su-zeit{display:flex;gap:16px;margin-left:12px}
 .su-sp{display:flex;flex-direction:column;gap:2px;font-weight:400}
 .su-sp input{width:68px}
 .su-ton{display:flex;gap:10px;align-items:center}
 .su-dlg,.su-meld{user-select:none}
 .su-text,.su-sel,.su-sp input{user-select:text}
 .su-knopf{background:#3B3B66;color:#F2F2F7;border:1px solid #6E6E9E;
   border-radius:3px;padding:3px 11px;font-size:13px;font-family:inherit;
   cursor:pointer}
 .su-knopf:hover{background:#4A4A7E}
 .su-fuss{display:flex;gap:12px;justify-content:center;margin-top:auto}
 .su-fuss .su-knopf{min-width:74px;font-weight:700}
 .su-meld{align-items:center;justify-content:center;gap:9px;padding:8px}
 .su-meldtext{width:86%;padding:6px 8px;text-align:center;font-size:13px;
   background:#35333D;border-radius:2px;min-height:22px;
   display:flex;align-items:center;justify-content:center;
   word-break:break-word}
 .su-meld .su-knopf{font-weight:700}
 /* ---------- Uhr (Clock.swf, v1.10) ----------------------------------
    The clock fills its stage 360 x 431 (see _uhr in the converter); the
    dialog is HTML in the foreignObject INSIDE the same scaling,
    so its px numbers are box units. */
 .cl .cl-taste{cursor:pointer}
 .cl .cl-taste:hover{filter:brightness(1.07)}
 .cl-taste:focus{outline:none}
 .cl-taste:focus-visible circle,.cl-taste:focus-visible path{
   stroke:#1F7AC0;stroke-width:2}
 /* ---------- dice cup (Dice.swf) -------------------------------------
    The cup is SVG in the reference scale 555 x 500 (see _wuerfel); the
    dialog is HTML in a foreignObject INSIDE the same scaling, so its px
    numbers are box units. The preview is HTML/CSS, no <svg>. */
 .di{cursor:pointer}
 .di .di-knopf{cursor:pointer}
 .di .di-knopf:hover{filter:brightness(1.18)}
 .di-knopf:focus{outline:none}
 .di-knopf:focus-visible circle{stroke:#1F7AC0;stroke-width:2}
 .di-flaeche{pointer-events:none}
 .di-body{flex-direction:row;gap:12px;align-items:stretch}
 .di-links{flex:1 1 auto;display:flex;flex-direction:column;gap:2px}
 .di-zeile{display:flex;align-items:center;justify-content:space-between;
   gap:12px;padding:6px 4px;border-bottom:1px solid #45434F;
   font-weight:700;cursor:pointer}
 .di-zeile:last-of-type{border-bottom:none}
 .di-zeile input{width:16px;height:16px;margin:0;accent-color:#8f8fd0;
   cursor:pointer}
 .di-rechts{flex:0 0 118px;display:flex;align-items:center;
   justify-content:center}
 .di-pv{width:110px;height:110px;border-radius:6px;background:#F2F2F5;
   border:1px solid #9AA0AB;display:flex;align-items:center;
   justify-content:center;box-sizing:border-box}
 .di-pv-w{width:78px;height:78px;border-radius:10px;position:relative;
   display:flex;align-items:center;justify-content:center;
   box-shadow:0 2px 4px #0004}
 .di-pv[data-typ="zahlen6"] .di-pv-w{background:radial-gradient(circle at
   32% 26%,#E4F0B4,#B2D055 62%,#7FAE33)}
 .di-pv[data-typ="zahlen10"] .di-pv-w{background:radial-gradient(circle at
   32% 26%,#F5A57F,#E2593A 62%,#B93A20)}
 .di-pv[data-typ="brueche"] .di-pv-w{background:radial-gradient(circle at
   32% 26%,#9CCEFA,#3C90F0 62%,#1F63B8)}
 .di-pv[data-typ="symbole"] .di-pv-w{background:radial-gradient(circle at
   32% 26%,#C4AEEF,#9B7AE0 62%,#6B47B5)}
 .di-pv-w>*{display:none}
 .di-pv[data-typ="zahlen6"] .di-pv-a{display:block;width:16px;height:16px;
   border-radius:50%;background:#FFFFFF}
 .di-pv[data-typ="zahlen10"] .di-pv-t{display:block;color:#FFFFFF;
   font-size:36px;font-weight:700;line-height:1}
 .di-pv[data-typ="symbole"] .di-pv-s{display:block;color:#FFFFFF;
   font-size:40px;font-weight:700;line-height:1}
 .di-pv[data-typ="brueche"] .di-pv-b{display:flex;flex-direction:column;
   align-items:center;color:#FFFFFF;font-weight:700;font-size:22px;
   line-height:1}
 .di-pv-b b,.di-pv-b em{font-style:normal}
 .di-pv-b i{display:block;width:26px;height:3px;background:#FFFFFF;
   margin:3px 0}
 /* ---------- Lehruhr (JudyClock.swf) --------------------------------
    Drag the hand; the button at bottom right switches the minute face. The hands
    are coupled as soon as dragging starts (see lmStellen in the JavaScript). */
 .lm [data-lm-griff]{cursor:grab}
 .lm.lm-zieht [data-lm-griff]{cursor:grabbing}
 .lm .lm-knopf{cursor:pointer}
 .lm .lm-knopf:hover{filter:brightness(1.06)}
 .lm-knopf:focus{outline:none}
 .lm-knopf:focus-visible rect{stroke:#1F7AC0;stroke-width:3}
 .cl-zonesel{width:100%}
 .cl-pvrow{display:flex;align-items:center;gap:10px;margin-top:2px}
 /* the preview is pure HTML/CSS (three rotated rectangles) -- an own <svg>
    in the dialog would break the <svg>...</svg> regex of the test tool */
 .cl-dlg .cl-pv{position:relative;flex:0 0 auto;width:68px;height:68px;
   margin-left:6px;box-sizing:border-box;border-radius:50%;
   background:#FBF8F0;border:1.5px solid #8A9099}
 .cl-pv .cl-pv-h{position:absolute;left:50%;bottom:50%;
   transform-origin:50% 100%;background:#2B2B2B;border-radius:2px}
 .cl-pv .cl-pv-std{width:4px;height:19px;margin-left:-2px}
 .cl-pv .cl-pv-min{width:3px;height:25px;margin-left:-1.5px}
 .cl-pv .cl-pv-sek{width:1.5px;height:29px;margin-left:-0.75px;
   background:#C0502F}
 .cl-pv .cl-pv-hub{position:absolute;left:50%;top:50%;width:7px;
   height:7px;margin:-3.5px 0 0 -3.5px;border-radius:50%;
   background:#C0502F}
 /* preview cell: analogue dial OR digital plate */
 .cl-dlg .cl-pvbox{display:flex;align-items:center;justify-content:center;
   width:104px;height:68px}
 .cl-dlg .cl-pv-dig{width:104px;height:44px;box-sizing:border-box;
   display:flex;flex-direction:column;align-items:center;
   justify-content:center;border-radius:5px;background:#DDE0E8;
   border:1px solid #8E93A2;color:#26263a;
   font-family:Consolas,"Courier New",monospace;font-weight:700}
 .cl-dlg .cl-pv-dig .cl-pv-zeit{font-size:15px;line-height:1.15}
 .cl-dlg .cl-pv-dig .cl-pv-apm{font-size:8px;line-height:1}
 /* ---------- Abstimmungs-Widget (VotingWidget, v0.58) ---------------
    dimensions in video pixels * --s (see _voting: s = object height / 645). */
 .vw-win{--tb:calc(var(--s)*35px);--bar:calc(var(--s)*90px);
   --row:calc(var(--s)*40px);width:100%;height:100%;box-sizing:border-box;
   display:flex;flex-direction:column;overflow:hidden;position:relative;
   background:#25242c;color:#e9e7ef;border-radius:calc(var(--s)*2px);
   font-family:"Segoe UI",Arial,Helvetica,sans-serif;user-select:none}
 .vw-tb{height:var(--tb);flex:0 0 auto;background:#2c2837;display:flex;
   align-items:center;justify-content:center;position:relative;
   color:#cfcdd6;border-radius:calc(var(--s)*2px) calc(var(--s)*2px) 0 0}
 .vw-tb .vw-ico{position:absolute;left:calc(var(--s)*12px);top:calc(var(--s)*7px);
   width:calc(var(--s)*22px);height:calc(var(--s)*22px)}
 .vw-tb .vw-ico svg{width:100%;height:100%;display:block}
 .vw-title{font-size:calc(var(--s)*13px)}
 /* checker pattern of the original: very fine, only a lightening */
 .vw-body{flex:1 1 auto;position:relative;overflow:hidden;
   background-image:
     repeating-linear-gradient(90deg,rgba(255,255,255,.014) 0 calc(var(--s)*48px),transparent calc(var(--s)*48px) calc(var(--s)*96px)),
     repeating-linear-gradient(0deg,rgba(255,255,255,.014) 0 calc(var(--s)*48px),transparent calc(var(--s)*48px) calc(var(--s)*96px))}
 .vw-head{position:absolute;top:calc(var(--s)*25px);right:calc(var(--s)*38px);
   font-size:calc(var(--s)*12.5px);color:#cfcdd6;z-index:2}
 .vw-stage{position:absolute;left:calc(var(--s)*18px);right:calc(var(--s)*18px);
   top:calc(var(--s)*55px);bottom:calc(var(--s)*2px);display:flex;
   align-items:center;justify-content:center;flex-direction:column;
   gap:calc(var(--s)*6px);min-height:0;overflow:hidden}
 .vw-hint{font-size:calc(var(--s)*26px);font-weight:700;text-align:center;
   line-height:1.25;max-width:calc(var(--s)*520px)}
 .vw-chart{width:100%;flex:1 1 auto;min-height:0;display:flex;
   align-items:center;justify-content:center;overflow:hidden}
 .vw-chart svg{width:100%;height:100%}
 /* view buttons: visible only after the start */
 .vw-views{height:var(--row);flex:0 0 auto;display:flex;gap:calc(var(--s)*2px);
   padding:0 calc(var(--s)*18px);background:#25242c}
 .vw-views[hidden]{display:none}
 .vw-vbtn{flex:1 1 0;display:flex;align-items:center;justify-content:center;
   gap:calc(var(--s)*8px);background:#2f283f;color:#e9e7ef;border:0;
   font:inherit;font-size:calc(var(--s)*12.5px);cursor:pointer;
   overflow:hidden;white-space:nowrap}
 .vw-vbtn svg{width:calc(var(--s)*22px);height:calc(var(--s)*22px);flex:0 0 auto}
 .vw-vbtn:hover{background:#3a3151}
 .vw-vbtn[data-an="1"]{background:#463a6e}
 /* untere Leiste */
 .vw-bar{height:var(--bar);flex:0 0 auto;background:#292733;
   border-top:1px solid #3b3947;display:flex;align-items:center;
   gap:calc(var(--s)*7px);padding:0 calc(var(--s)*18px)}
 .vw-start{width:calc(var(--s)*50px);height:calc(var(--s)*50px);flex:0 0 auto;
   border-radius:50%;background:#1b1a22;border:calc(var(--s)*3.5px) solid #e21b5c;
   display:flex;align-items:center;justify-content:center;cursor:pointer;
   position:relative;padding:0}
 .vw-start .vw-ring{position:absolute;inset:calc(var(--s)*-3.5px);
   border-radius:50%;pointer-events:none}
 .vw-start .vw-glyph{width:0;height:0;border-left:calc(var(--s)*13px) solid #dfe3ee;
   border-top:calc(var(--s)*8px) solid transparent;
   border-bottom:calc(var(--s)*8px) solid transparent;
   margin-left:calc(var(--s)*4px)}
 .vw-start[data-ph="live"] .vw-glyph,.vw-start[data-ph="count"] .vw-glyph{
   width:calc(var(--s)*14px);height:calc(var(--s)*14px);border:0;margin:0;
   background:#dfe3ee;border-radius:calc(var(--s)*1.5px)}
 .vw-start[data-ph="live"],.vw-start[data-ph="count"]{border-color:#1e91f9}
 .vw-hand{width:calc(var(--s)*20px);height:calc(var(--s)*26px);flex:0 0 auto;
   display:flex;align-items:center}
 .vw-hand svg{width:100%;height:100%}
 .vw-pills{display:flex;gap:calc(var(--s)*7px);align-items:center}
 .vw-pill{width:calc(var(--s)*26px);height:calc(var(--s)*26px);border:0;
   border-radius:50%;background:var(--c);color:#fff;font-weight:700;
   font-size:calc(var(--s)*14px);cursor:pointer;display:flex;
   align-items:center;justify-content:center;padding:0;font-family:inherit}
 .vw-pill:hover{filter:brightness(1.18)}
 .vw-pill:disabled{cursor:default;filter:none}
 .vw-spacer{flex:1 1 auto}
 .vw-ico-btn{width:calc(var(--s)*26px);height:calc(var(--s)*26px);flex:0 0 auto;
   background:transparent;border:0;padding:0;cursor:pointer;opacity:.85}
 .vw-ico-btn:hover{opacity:1}
 .vw-ico-btn svg{width:100%;height:100%;display:block}
 /* tables of the "table" and "results" views */
 .vw-tbl{width:100%;height:100%;overflow:auto;font-size:calc(var(--s)*12.5px)}
 .vw-tbl table{width:100%;border-collapse:collapse;table-layout:fixed}
 .vw-tbl th{background:#44424e;color:#f2f0f6;text-align:left;font-weight:600;
   padding:calc(var(--s)*10px) calc(var(--s)*12px);
   border-right:2px solid #25242c;border-bottom:2px solid #25242c}
 .vw-tbl td{padding:calc(var(--s)*12px) calc(var(--s)*12px);
   border-right:2px solid #25242c;border-bottom:1px solid #3a3844}
 .vw-tbl tr:nth-child(odd) td{background:#32313a}
 .vw-tbl tr:nth-child(even) td{background:#2b2a33}
 .vw-dot{display:inline-block;width:calc(var(--s)*13px);height:calc(var(--s)*13px);
   border-radius:50%;vertical-align:middle}
 .vw-haken{color:#26a04a;font-weight:700}
 .vw-opt{padding:0 calc(var(--s)*18px) calc(var(--s)*10px);width:100%;
   box-sizing:border-box;display:flex;align-items:center;
   gap:calc(var(--s)*8px);font-size:calc(var(--s)*12.5px);
   color:#cfccd6;flex:0 0 auto}
 .vw-opt input{width:calc(var(--s)*15px);height:calc(var(--s)*15px);margin:0}
 .vw-opt.right{margin-left:auto}
 .vw-cd{position:relative;width:100%;height:100%}
 .vw-cd svg{width:100%;height:100%}
 /* minimised view (ActiveView="MinimisedResults"): bar only */
 .vw-win[data-mini="1"] .vw-tb,
 .vw-win[data-mini="1"] .vw-body,
 .vw-win[data-mini="1"] .vw-views{display:none}
 .vw-win[data-mini="1"]{justify-content:center;background:transparent;
   height:auto}
 .vw-win[data-mini="1"] .vw-bar{height:calc(var(--s)*143.5px);border-top:0}
 /* settings dialog (gear): question type only */
 .vw-dlg{position:absolute;inset:0;background:#0b0a10cc;display:flex;
   align-items:center;justify-content:center;z-index:5}
 .vw-dlg[hidden]{display:none}
 .vw-dlgbox{background:#2f283f;border:1px solid #4a415e;border-radius:calc(var(--s)*3px);
   padding:calc(var(--s)*16px) calc(var(--s)*18px);min-width:calc(var(--s)*300px);
   display:flex;flex-direction:column;gap:calc(var(--s)*10px);
   box-shadow:0 calc(var(--s)*6px) calc(var(--s)*18px) #0008}
 .vw-dlgh{font-size:calc(var(--s)*14px);font-weight:600;color:#f2f0f6;
   display:flex;align-items:center;gap:calc(var(--s)*8px)}
 .vw-dlgrow{display:flex;align-items:center;gap:calc(var(--s)*8px);
   font-size:calc(var(--s)*13px);color:#e9e7ef}
 .vw-dlgrow b{font-family:Consolas,monospace;color:#8bc4ff}
 .vw-dlgrow input[type=radio]{width:calc(var(--s)*15px);height:calc(var(--s)*15px);margin:0}
 .vw-anz{width:calc(var(--s)*56px);font:inherit;font-size:calc(var(--s)*13px);
   padding:calc(var(--s)*2px) calc(var(--s)*4px);border-radius:calc(var(--s)*3px);
   border:1px solid #6a6180;background:#1c1a24;color:#f2f0f6}
 .vw-dlgf{display:flex;gap:calc(var(--s)*8px);justify-content:flex-end;
   margin-top:calc(var(--s)*6px)}
 .vw-dlgf button{font:inherit;font-size:calc(var(--s)*13px);padding:calc(var(--s)*5px) calc(var(--s)*14px);
   border-radius:calc(var(--s)*3px);border:1px solid #6a6180;background:#3a3151;
   color:#f2f0f6;cursor:pointer}
 .vw-dlgf button.vw-ok{background:#5b4b9a;border-color:#7e6ec0}
 .vw-dlgf button:hover{filter:brightness(1.15)}
 /* ---------- Kompakte Ansicht (vk) -------------------------------------
    Reference 1:1 from two original screenshots: 340x250 with two
    answer rows, 340x160 with one. All dimensions in reference pixels * --k
    (vwKompaktMasse setzt --k = min(1, w/340, h/242)). */
 [hidden]{display:none !important}
 .vw-wrap{position:relative;width:100%;height:100%}
 .vk{position:absolute;left:0;top:0;width:calc(var(--k)*340px);
   height:calc(var(--k)*var(--vkh,242px));background:#2a2833;display:flex;
   flex-direction:column;overflow:hidden;
   border-radius:calc(var(--k)*18px)}
 .vk-kopf{position:relative;height:calc(var(--k)*112px);flex:0 0 auto}
 .vk-start{position:absolute;left:calc(var(--k)*6px);top:calc(var(--k)*6px);
   width:calc(var(--k)*100px);height:calc(var(--k)*100px);border-radius:50%;
   background:#1e1c24;border:calc(var(--k)*7px) solid #e8175c;
   display:flex;align-items:center;justify-content:center;cursor:pointer;
   padding:0}
 .vk-start .vk-glyph{width:0;height:0;
   border-left:calc(var(--k)*30px) solid #eef0f6;
   border-top:calc(var(--k)*18px) solid transparent;
   border-bottom:calc(var(--k)*18px) solid transparent;
   margin-left:calc(var(--k)*7px)}
 .vk-start[data-ph="live"] .vk-glyph,
 .vk-start[data-ph="count"] .vk-glyph{width:calc(var(--k)*30px);
   height:calc(var(--k)*30px);border:0;margin:0;background:#eef0f6;
   border-radius:calc(var(--k)*3px)}
 .vk-zaehler{position:absolute;left:calc(var(--k)*112px);
   top:calc(var(--k)*28px);display:flex;align-items:center;
   gap:calc(var(--k)*8px);font-size:calc(var(--k)*22px);color:#f0eef5}
 .vk-haken{color:#3fbf5f;font-size:calc(var(--k)*24px);font-weight:700}
 .vk-ico{position:absolute;right:calc(var(--k)*96px);top:calc(var(--k)*26px);
   width:calc(var(--k)*34px);height:calc(var(--k)*34px)}
 .vk-ico svg{width:100%;height:100%;display:block}
 .vk-knoepfe{position:absolute;right:calc(var(--k)*12px);
   top:calc(var(--k)*12px);display:flex;flex-direction:column;
   gap:calc(var(--k)*8px)}
 .vk-btn{position:absolute;right:calc(var(--k)*12px);top:calc(var(--k)*12px);
   width:calc(var(--k)*44px);height:calc(var(--k)*44px);
   border-radius:calc(var(--k)*9px);background:#38343f;border:0;padding:0;
   cursor:pointer;display:flex;align-items:center;justify-content:center}
 .vk-btn:hover{filter:brightness(1.2)}
 .vk-btn svg{width:calc(var(--k)*26px);height:calc(var(--k)*26px)}
 .vk-panel{margin:0 calc(var(--k)*12px) calc(var(--k)*12px);
   flex:0 0 auto;background:#332f3d;border-radius:calc(var(--k)*12px);
   display:flex;align-items:center;justify-content:center;
   padding:calc(var(--k)*8px);overflow:hidden}
 .vk-pillen{display:grid;grid-template-columns:repeat(5,auto);
   gap:calc(var(--k)*10px);justify-items:center;align-items:center}
 .vk-pillen .vw-pill{width:calc(var(--k)*44px);height:calc(var(--k)*44px);
   font-size:calc(var(--k)*22px)}

 /* document object (<Document>): icon + file name, click opens the file */
 g.obj[data-doc]{cursor:pointer}
 .dok-name{font:10px/1.15 Arial,Helvetica,sans-serif;color:#2b2b2b;
   text-align:center;overflow:hidden;word-break:break-word;
   display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical}
 [data-tool].aktiv{filter:drop-shadow(0 0 3px #2a7)}
/* cloze: ALL gaps equally wide -- otherwise the length gives the word away;
   the width comes as CSS variable (longest word of the bank + slack) */
 /* CreateText: user-created text field */
 .neutext{width:100%;height:100%;box-sizing:border-box;padding:4px 6px;
   background:#ffffff;border:1px dashed #9a9a9a;border-radius:3px;
   font:16px Arial,Helvetica,sans-serif;color:#111;overflow:hidden;
   outline:none}
 .neutext:focus{border-color:#1F7AC0}
 /* ClozeMode: over a text the pointer shows that a click turns a word into a
    gap */
 body[data-mode="cloze"] .neutext, body[data-mode="cloze"] .etext{cursor:pointer}
 .luecke{display:inline-block;width:var(--lueckebreite,4em);height:1.05em;
   line-height:1.05em;vertical-align:-0.22em;border-bottom:1.6px solid #111;
   margin:0 0.12em;text-align:center;white-space:nowrap;overflow:hidden}
 .luecke.hat-wort{border-bottom-color:transparent;cursor:pointer;
   width:auto;padding:0 3px}
/* list marker follows the size of the list content (::marker would take the
   <li> size). --li-fs comes from _list_html. */
 .etext li::marker{font-size:var(--li-fs,1em);color:var(--li-color,#000)}
/* read with me: the mark lifts the word slightly */
 .lm-wort.lm-aktiv{position:relative;top:-0.20em}
 body[data-mode="read"] .page svg{cursor:pointer}
 body[data-mode="read"] g.obj{cursor:pointer !important}
/* word bank: movable rectangle over the page (the XML holds no geometry) */
 .wb{position:fixed;left:50%;bottom:74px;transform:translateX(-50%);
   min-width:250px;max-width:min(560px,86vw);min-height:104px;
   background:#fffdf2;border:2px solid #444;border-radius:8px;
   box-shadow:0 8px 28px #0008;z-index:30;color:#222;
   display:flex;flex-direction:column;touch-action:none}
 .wb[hidden]{display:none}
 .wb-kopf{display:flex;align-items:center;justify-content:space-between;gap:12px;
   padding:6px 10px;background:#e8e4d0;border-bottom:1px solid #bbb;
   border-radius:6px 6px 0 0;font:600 13px system-ui,sans-serif;
   cursor:grab;user-select:none}
 .wb-kopf button{border:0;background:transparent;font-size:17px;cursor:pointer;
   color:#444;line-height:1;padding:0 2px}
 .wb-inhalt{display:flex;flex-wrap:wrap;gap:8px;padding:12px;align-content:flex-start}
 .wb-wort{padding:4px 10px;border:1px solid #7a7a55;border-radius:5px;background:#fff;
   font:15px/1.25 Arial,Helvetica,sans-serif;cursor:grab;user-select:none;
   touch-action:none}
 .wb-wort.zieht{opacity:.4}
 .wb-geist{position:fixed;z-index:40;pointer-events:none;padding:4px 10px;
   border:1px solid #7a7a55;border-radius:5px;background:#fff;
   font:15px/1.25 Arial,Helvetica,sans-serif;transform:translate(-50%,-50%);
   box-shadow:0 4px 14px #0006}
 body[data-mode="pen"] .page svg{cursor:crosshair}
 body[data-mode="pen"] g.obj{cursor:crosshair !important}
 body[data-mode="dist"] .page svg{cursor:crosshair}
 body[data-mode="erase"] .page svg{cursor:cell}
 body[data-mode="erase"] g.obj{cursor:cell !important}
 /* current page: grey in the bar */
 #nav button.aktiv{background:#4a4a4a;border-color:#8a8a8a;color:#fff}
/* TTS language selector (GUI substitute, only for files with TTS) */
#nav .tts-wahl{color:#8fd;font-size:13px;display:inline-flex;
  align-items:center;gap:6px}
#nav .tts-wahl select{padding:5px 8px;border:1px solid #666;background:#111;
  color:#eee;border-radius:4px;font-size:13px}
 aside.notizen{position:fixed;right:12px;top:12px;max-width:430px;max-height:70vh;overflow:auto;
   background:#fffbe6;color:#222;padding:10px 14px;border-radius:8px;z-index:20;
   box-shadow:0 6px 24px #0007;font-size:14px;line-height:1.45}
 aside.notizen h3{margin:0 0 6px;font-size:15px}
 aside.notizen pre{margin:0;white-space:pre-wrap;font-family:inherit}
/* ---------- Zufallsgenerator (randomItem, v1.23) --------------------- */
 .zf-dlg{width:100%;height:100%;box-sizing:border-box;display:flex;
   flex-direction:column;background:#2E2E38;border:1px solid #6E6E9E;
   border-radius:6px;color:#EEE;font:13px/1.3 Arial,Helvetica,sans-serif}
 .zf-body{display:flex;flex-direction:column;gap:6px;overflow:auto}
 .zf-zeile{display:flex;align-items:center;gap:8px}
 .zf-zeile span{flex:1 1 auto}
 .zf-zeile b{min-width:34px;text-align:center;font-size:15px}
 .zf-step{width:24px;height:24px;border-radius:4px;border:1px solid #6E6E9E;
   background:#3B3B66;color:#F2F2F7;font:700 14px/1 Arial;cursor:pointer}
 .zf-step:hover{background:#4A4A7E}
 .zf-liste{display:grid;grid-template-columns:1fr 1fr;gap:6px}
 .zf-lek{display:flex;align-items:center;gap:8px;text-align:left;padding:6px 8px;
   border-radius:4px;border:1px solid #6E6E9E;background:#3B3B66;
   color:#F2F2F7;font:12px/1.2 Arial;cursor:pointer}
 .zf-lek:hover{background:#4A4A7E}
 .zf-sym{flex:0 0 auto;width:16px;height:16px;border-radius:50%;
   background:#C4601C;display:inline-block}
 .zf-sym-z{background:#1A56A8}
 .zf-leer{opacity:.75;font-style:italic}
 /* settings: the fields are typed directly (foreignObject over the field) */
 .zf-editbox{width:100%;height:100%;display:flex;align-items:center;
   justify-content:center;background:transparent}
 g.zf-taste,g.zf-dreh,g.zf-kachel,g.zf-pfeil,g.zf-blatt{cursor:pointer}
 /* no browser focus frame: it drew a box around the whole hit area */
 g.zf-taste:focus,g.zf-taste:focus-visible,g.zf-dreh:focus,
 g.zf-kachel:focus,g.zf-pfeil:focus,g.zf-blatt:focus{outline:none}
 .zf-inp{width:100%;height:100%;box-sizing:border-box;border:none;
   background:transparent;text-align:center;outline:none;
   font:600 46px/1 Arial,Helvetica,sans-serif;color:#1B1B1B}
/* ---------- Matching pairs (matching_pair) -------------------------- */
 .mp-fo{overflow:hidden}
 .mp-win{position:relative;width:100%;height:100%;box-sizing:border-box;
   overflow:hidden;border-radius:10px;border:1px solid #1B3E56;
   background:linear-gradient(180deg,#4E92C0,#33739F 58%,#2B6289);
   color:#fff;font:13px/1.25 Arial,Helvetica,sans-serif;user-select:none}
 .mp-head{position:absolute;left:0;right:0;top:0;height:30px;display:flex;
   align-items:center;padding:0 52px 0 10px;background:rgba(12,42,64,.42);z-index:4}
 .mp-time{display:flex;align-items:center;gap:6px;border:none;background:none;
   color:#fff;font:700 14px/1 Arial,Helvetica,sans-serif;cursor:pointer;padding:0}
 .mp-ring{width:18px;height:18px;border-radius:50%;background:#F2C230;color:#1B3E56;
   display:flex;align-items:center;justify-content:center;font-size:9px}
 .mp-htitle{flex:1 1 auto;text-align:center;font-size:15px;white-space:nowrap;
   overflow:hidden;text-overflow:ellipsis}
 .mp-jester{position:absolute;right:2px;top:0;width:50px;height:46px;cursor:pointer;z-index:6}
 .mp-jester svg{width:100%;height:100%}
 .mp-stage{position:absolute;left:0;right:0;top:0;bottom:0;display:flex;
   flex-direction:column;align-items:center;justify-content:center;gap:8px;padding:8px}
 .mp-stage.mp-ungs{top:30px;bottom:36px}
 .mp-foot{position:absolute;left:0;right:0;bottom:0;height:36px;display:flex;
   align-items:center;justify-content:center;gap:10px;background:rgba(12,42,64,.42);z-index:4}
 .mp-fbtn{width:52px;height:24px;border-radius:6px;border:1px solid #17405F;
   background:linear-gradient(180deg,#79B4E0,#2E6EA6);cursor:pointer;
   display:flex;align-items:center;justify-content:center;padding:0}
 .mp-fbtn:disabled{opacity:.45;cursor:default}
 .mp-fbtn svg{width:32px;height:18px}
 .mp-pg{min-width:30px;height:24px;border-radius:6px;border:1px solid #17405F;
   background:linear-gradient(180deg,#79B4E0,#2E6EA6);color:#F2C230;
   font:700 15px/1 Arial,Helvetica,sans-serif;display:flex;align-items:center;
   justify-content:center;box-sizing:border-box}
 .mp-big{font:700 34px/1.1 Arial,Helvetica,sans-serif;letter-spacing:.5px;text-align:center}
 .mp-jart{width:150px;height:150px}
 .mp-jart svg{width:100%;height:100%}
 .mp-grid{display:grid;gap:10px;justify-content:stretch;align-content:stretch;
   width:100%;height:100%;padding:12px 34px;box-sizing:border-box}
 .mp-card{position:relative;border-radius:7px;cursor:pointer;overflow:hidden;
   transition:transform .14s ease;transform-origin:50% 50%;
   box-shadow:0 2px 5px rgba(0,0,0,.35)}
 .mp-card.mp-mid{transform:scaleX(.05)}
 .mp-face{background:#fff;border:2px solid #D8DEE4;box-sizing:border-box;
   display:flex;align-items:center;justify-content:center;padding:4px;
   color:#1B1B1B;font:700 15px/1.15 Arial,Helvetica,sans-serif;text-align:center}
 .mp-face.mp-done{border-color:#E9B21E;box-shadow:0 0 0 2px #F6D455,0 2px 5px rgba(0,0,0,.35)}
 .mp-back{background:linear-gradient(180deg,#C02B33,#9C1B24);
   border:2px solid #E6E9EC;box-sizing:border-box;
   box-shadow:inset 0 0 0 4px rgba(255,255,255,.16),0 2px 5px rgba(0,0,0,.35)}
 .mp-back svg{position:absolute;left:50%;top:50%;width:60%;height:60%;
   transform:translate(-50%,-50%)}
 .mp-pic{width:88%;height:88%;display:flex;align-items:center;justify-content:center}
 .mp-pic svg{width:100%;height:100%}
 .mp-noimg{background:#EEF2F5;border:1px dashed #B9C4CC;border-radius:4px}
 .mp-emoji{font-size:38px;line-height:1;font-family:'Apple Color Emoji','Segoe UI Emoji','Noto Color Emoji',sans-serif}
 .mp-menu-btn{width:62%;max-width:340px;height:44px;border-radius:8px;
   border:1px solid #7A1A1E;background:linear-gradient(180deg,#D23A3F,#A81E26);
   color:#fff;font:700 15px/1 Arial,Helvetica,sans-serif;cursor:pointer;margin:5px 0}
 .mp-edit{position:absolute;left:0;right:0;top:0;bottom:36px;display:flex;
   flex-direction:column;align-items:center;padding:6px 14px 0;box-sizing:border-box;gap:6px}
 .mp-etitle{width:78%;height:26px;border:none;border-radius:2px;text-align:center;
   background:rgba(255,255,255,.18);color:#fff;outline:none;
   font:16px/26px Arial,Helvetica,sans-serif}
 .mp-etitle::placeholder{color:#D7E6F0}
 .mp-ehint{margin:0;text-align:center;font-size:11.5px;max-width:94%}
 .mp-epairs{display:grid;grid-template-columns:repeat(3,1fr);gap:8px;width:100%;
   margin-top:2px;flex:1 1 auto;align-content:start}
 .mp-epair{border:2px solid #E3E6E9;border-radius:6px;cursor:text;
   background:linear-gradient(180deg,#C02B33,#9C1B24);padding:4px 8px 6px;
   box-sizing:border-box}
 .mp-epair b{display:block;text-align:center;font-size:12.5px;margin-bottom:3px}
 .mp-epair input{display:block;width:100%;box-sizing:border-box;border:none;
   height:23px;margin:0 0 3px;padding:0 5px;background:#fff;outline:none;
   cursor:text;user-select:text;-webkit-user-select:text;
   color:#1B1B1B;font:700 13px/23px Arial,Helvetica,sans-serif}
 .mp-epair input:focus{box-shadow:0 0 0 2px #F2C230}
 .mp-dots{display:flex;gap:6px;margin:2px 0 4px}
 .mp-dot{width:12px;height:12px;border-radius:50%;background:#20384C;cursor:pointer}
 .mp-dot.on{background:#F2C230}
 .mp-end{position:absolute;left:12%;right:12%;top:30%;border-radius:10px;
   background:linear-gradient(180deg,#C7272E,#93171F);border:1px solid #6E1216;
   padding:14px 10px;text-align:center;box-shadow:0 6px 18px rgba(0,0,0,.4)}
 .mp-end h2{margin:0 0 8px;font:700 30px/1.05 Arial,Helvetica,sans-serif}
 .mp-end p{margin:0;font-size:13px}
 .mp-help{position:absolute;left:9%;right:9%;top:10%;bottom:16%;border-radius:8px;
   background:#fff;color:#111;border:3px solid #2E6EA6;padding:12px 14px 40px;
   box-sizing:border-box;overflow:auto;font-size:13px;line-height:1.35;
   text-align:center;z-index:9}
 .mp-help .mp-okbtn{position:absolute;left:50%;bottom:6px;transform:translateX(-50%);
   width:70px;height:24px;border-radius:6px;border:1px solid #17405F;cursor:pointer;
   background:linear-gradient(180deg,#79B4E0,#2E6EA6);color:#fff;
   font:700 12px/1 Arial,Helvetica,sans-serif}
 .mp-side{position:absolute;top:50%;transform:translateY(-50%);width:26px;height:34px;
   border:none;background:none;cursor:pointer;padding:0;z-index:3}
 .mp-side svg{width:26px;height:22px}
 .mp-side:disabled{opacity:.3;cursor:default}
 .mp-side-l{left:4px}
 .mp-side-r{right:4px}
 .mp-tiles{display:grid;grid-template-columns:repeat(3,1fr);gap:10px;width:82%}
 .mp-tile{height:62px;border-radius:7px;border:3px solid #E3E6E9;color:#fff;
   background:linear-gradient(180deg,#C02B33,#9C1B24);cursor:pointer;
   font:700 12.5px/1.15 Arial,Helvetica,sans-serif;padding:4px 6px;
   box-sizing:border-box;display:flex;align-items:center;justify-content:center;
   text-align:center}
 .mp-tile.on{border-color:#F2C230;box-shadow:0 0 0 2px #F6D455}
 .mp-tile.off{opacity:.4;cursor:default}
 .mp-none{font-size:13px;text-align:center;padding:0 20px}
/* ---------- Chart maker (chart) ------------------------------------- */
 .ch-fo{overflow:hidden}
 .ch-win{position:relative;width:100%;height:100%;overflow:hidden;box-sizing:border-box}
 .ch-panel{position:absolute;left:0;top:0;height:398px;box-sizing:border-box;
   display:flex;flex-direction:column;border-radius:12px;overflow:hidden;
   background:linear-gradient(180deg,#4b4553,#3b3642 45%,#2f2b36);
   color:#fff;font:12px/1.2 Arial,Helvetica,sans-serif;user-select:none;
   transform-origin:0 0}
 .ch-head{flex:0 0 38px;display:flex;align-items:center;justify-content:center;
   font:700 14px/1 Arial,Helvetica,sans-serif}
 .ch-body{flex:1 1 auto;display:flex;align-items:stretch;gap:8px;
   padding:0 7px;min-height:0}
 .ch-table{flex:0 0 196px;width:196px;display:flex;flex-direction:column;
   background:#454451;border-radius:5px;overflow:hidden}
 .ch-table[hidden]{display:none}
 .ch-thead{flex:0 0 25px;display:flex;
   background:linear-gradient(180deg,#83aecb,#4d7089);
   font:700 12px/25px Arial,Helvetica,sans-serif}
 .ch-thead span{overflow:hidden;white-space:nowrap;padding:0 5px}
 .ch-thead span:first-child{width:98px;border-right:1px solid #37566b}
 .ch-thead span:last-child{flex:1 1 auto}
 .ch-tr{flex:0 0 24px;display:flex;border-top:1px solid #383741;background:#4e4c59}
 .ch-tr:nth-child(odd){background:#464452}
 .ch-in{width:98px;flex:0 0 98px;height:24px;box-sizing:border-box;border:none;
   border-right:1px solid #383741;background:transparent;color:#e9e9f0;
   font:12px/1 Arial,Helvetica,sans-serif;padding:0 5px;outline:none;
   cursor:text;user-select:text;-webkit-user-select:text}
 .ch-in+.ch-in{flex:1 1 auto;width:auto;border-right:none}
 .ch-in:focus{background:#fff;color:#222}
 .ch-chart{flex:1 1 auto;min-width:0;border-radius:5px;overflow:hidden;
   background:linear-gradient(180deg,#cfd9e5,#edf1f7 55%,#fff)}
 .ch-chart svg{display:block;width:100%;height:100%}
 .ch-foot{flex:0 0 37px;display:flex;align-items:center;padding:0 8px;
   font:12px/1 Arial,Helvetica,sans-serif}
 .ch-cb{display:flex;align-items:center;gap:6px;margin-right:auto;cursor:pointer;
   white-space:nowrap}
 .ch-cb input{appearance:none;-webkit-appearance:none;width:14px;height:14px;margin:0;
   border:1px solid #b9b9c6;border-radius:2px;background:#fff;cursor:pointer;
   position:relative}
 .ch-cb input:checked::after{content:'✓';position:absolute;left:0;top:-3px;
   color:#222;font:700 12px/16px Arial,Helvetica,sans-serif}
 .ch-rb{display:flex;align-items:center;gap:5px;cursor:pointer;white-space:nowrap;
   margin-left:12px}
 .ch-rb input{appearance:none;-webkit-appearance:none;width:16px;height:16px;margin:0;
   border-radius:50%;background:#141414;cursor:pointer;position:relative}
 .ch-rb input:checked::after{content:'';position:absolute;left:3px;top:3px;
   width:10px;height:10px;border-radius:50%;background:#6a2fe0}
/* ---------- Calculator (Calculator.swf) ------------------------------ */
 .ka-fo{overflow:hidden}
 .ka-win{width:100%;height:100%;display:flex;align-items:center;justify-content:center;
   box-sizing:border-box}
 .ka-panel{flex:0 0 auto;width:237px;height:352px;box-sizing:border-box;border-radius:7px;
   padding:6px 7px 7px;display:flex;flex-direction:column;transform-origin:50% 50%;
   background:linear-gradient(180deg,#b3aeea 0%,#8f86dc 12%,#6f63cd 60%,#5247b4 100%);
   box-shadow:inset 0 0 0 1px #4a3f9e;user-select:none;-webkit-user-select:none;
   font-family:Arial,Helvetica,sans-serif}
 .ka-disp{flex:0 0 54px;margin:2px 4px 6px;border-radius:5px;box-sizing:border-box;
   display:flex;align-items:flex-end;justify-content:space-between;padding:2px 8px 3px;
   background:linear-gradient(180deg,#9aa3bb 0%,#c9d0e6 22%,#d5d9e8 100%);
   border:1px solid #7f88a4;color:#111;overflow:hidden;white-space:nowrap}
 .ka-num{margin-left:auto;font:400 34px/1 Arial,Helvetica,sans-serif}
 .ka-angle{display:flex;gap:4px;align-self:flex-end;margin-bottom:3px;
   font:700 9px/1 Arial,Helvetica,sans-serif;letter-spacing:.3px;color:#5a6274}
 .ka-angle span{padding:1px 3px;border-radius:2px}
 .ka-angle span.ka-on{background:#111;color:#fff}
 .ka-pad{flex:1 1 auto;border-radius:6px;padding:6px;display:grid;
   grid-template-columns:repeat(4,1fr);grid-auto-rows:1fr;gap:5px;
   background:linear-gradient(180deg,#3b3745,#33313c 45%,#2c2a34)}
 .ka-k{display:flex;align-items:center;justify-content:center;border:none;margin:0;
   padding:0;border-radius:6px;cursor:pointer;font:700 19px/1 Arial,Helvetica,sans-serif;
   color:#1b1b21;text-shadow:0 1px 0 rgba(255,255,255,.5);
   box-shadow:0 1px 0 rgba(0,0,0,.45)}
 .ka-k:active{filter:brightness(.88)}
 .ka-k-g{background:linear-gradient(180deg,#e3e7ef,#b7c0d1 60%,#98a3b8);font-size:12px}
 .ka-k-l{background:linear-gradient(180deg,#a595d6,#7f6cc0 60%,#63509f);color:#fff;
   text-shadow:0 1px 0 rgba(0,0,0,.4);font-size:15px}
 .ka-k-k{background:linear-gradient(180deg,#6b6f78,#2f3038 55%,#15151a);color:#fff;
   text-shadow:0 1px 0 rgba(0,0,0,.5);font-size:18px}
 .ka-k-w{background:linear-gradient(180deg,#f2f4f8,#cdd3e0 60%,#aab2c4);font-size:22px}
 .ka-k-b{background:linear-gradient(180deg,#5a8fd0,#2f68b4 60%,#1f4d95);color:#fff;
   text-shadow:0 1px 0 rgba(0,0,0,.4);font-size:22px}
 .ka-span{grid-column:span 2}
 .ka-sci{padding:5px 6px 6px}
 .ka-sci .ka-disp{flex:0 0 58px;padding:1px 7px 3px}
 .ka-sci .ka-num{font-size:28px}
 .ka-top{display:flex;gap:4px;margin:1px 3px 5px;flex:0 0 58px}
 .ka-top .ka-disp{flex:1 1 auto;margin:0;height:auto}
 .ka-shift{flex:0 0 42px;border-radius:5px;font:700 9px/1 Arial,Helvetica,sans-serif;
   letter-spacing:.4px;color:#fff;text-shadow:0 1px 0 rgba(0,0,0,.4);
   background:linear-gradient(180deg,#6a5cc6,#493c9d 60%,#34287a)}
 .ka-shift.ka-on{background:linear-gradient(180deg,#f6cf62,#e0a413 60%,#b98206);
   color:#1b1b21;text-shadow:none}
 .ka-s{visibility:hidden;background:#c62828!important;color:#fff!important}
 .ka-s.ka-on{visibility:visible}
 .ka-k.ka-sm{font-size:9px}
 .ka-pad-8{grid-template-columns:repeat(8,1fr);gap:4px;padding:5px}
 .ka-pad-8 .ka-k{font-size:13px;border-radius:5px}
 .ka-pad-8 .ka-k-w{font-size:16px}
 .ka-pad-8 .ka-k-b{font-size:16px}
 .ka-pad-8 .ka-k-k{font-size:14px}
 .ka-pad-8 .ka-k-l{font-size:12px}
 .ka-pad-8 .ka-k-g{font-size:10px}
</style></head><body __KOEPER__>
__PAGES__
__AUDIO__
__SUTOENE__
__DOKUMENTE__
__ZFLEK__
__MPMENU__
__WBBOX__
<nav id="nav">__NAV____LMBTN____WBBTN____NOTESBTN____DISTBTN____ERASERBTN____TTSWAHL__
<button data-cmd="freeze" data-i18n="sperren">sperren</button>
<button data-cmd="full" data-i18n="vollbild">Vollbild</button></nav>
<script>
// ---------------------------------------------------------------- text fitting
// Easiteach shrinks text until it fits its frame.
function autofit(root){
  // tables (data-fixed) bring their own size -- do not scale them down.
  root.querySelectorAll('foreignObject > div:not([data-fixed])').forEach(d=>{
    const inner = d.firstElementChild; if(!inner) return;
    let s=parseFloat(getComputedStyle(d).fontSize), start=s, guard=0;
    while((inner.offsetHeight>d.clientHeight+0.5 || inner.offsetWidth>d.clientWidth+0.5)
          && s>5 && guard++<400){
      s-=0.5; d.style.fontSize=s+'px';
    }
    if(s<start-0.5) d.dataset.fitted=Math.round(s*10)/10;
  });
}
// gaps in the cloze: all EQUALLY wide (otherwise the length gives the
// word away). The width is measured on the REAL type size (largest word of the
// word bank + some slack) instead of estimated -- the estimate from the character count
// was up to 15 % too wide and shifted the line breaks.
// Must run BEFORE autofit(): the width decides how much text fits in the box
// fits.
// measure the width of a text in the font of a reference element -- for the
// gaps: all equally wide, but as wide as the longest word, measured
// instead of estimated.
function textBreite(t, ref){
  const cs=getComputedStyle(ref);
  const p=document.createElement('span');
  p.style.cssText='position:absolute;left:-9999px;top:0;visibility:hidden;'
    +'white-space:pre;font-style:'+cs.fontStyle+';font-weight:'+cs.fontWeight
    +';font-size:'+cs.fontSize+';font-family:'+cs.fontFamily;
  p.textContent=t;
  document.body.appendChild(p);
  const b=p.getBoundingClientRect().width;
  p.remove();
  return Math.ceil(b);
}
function lueckenBreite(){
  document.querySelectorAll('.page[data-wortbank]').forEach(p=>{
    const woerter=(p.dataset.wortbank||'').split('|').filter(Boolean);
    const ref=p.querySelector('.luecke');
    if(!woerter.length || !ref) return;
    const cs=getComputedStyle(ref);
    const probe=document.createElement('span');
    probe.style.cssText='position:absolute;left:-9999px;top:0;visibility:hidden;'
      + 'white-space:pre;font-style:'+cs.fontStyle+';font-weight:'+cs.fontWeight
      + ';font-size:'+cs.fontSize+';font-family:'+cs.fontFamily;
    document.body.appendChild(probe);
    let breit=0;
    woerter.forEach(w=>{ probe.textContent=w;
      breit=Math.max(breit, probe.getBoundingClientRect().width); });
    probe.remove();
    p.style.setProperty('--lueckebreite', (Math.ceil(breit)+6)+'px');
  });
}
lueckenBreite();
autofit(document);

// ------------------------------------------- interaction (LockStateValue)
//   Lock           fixiert
//   None           frei verschiebbar
//   LockVertical   locked vertically    => horizontal only
//   LockHorizontal locked horizontally  => vertical only
//   Clone          dragging creates a copy, the original stays
//   AllowRotation  fixed, but rotates: dragging the body turns it about its
//                  centre (no handles), like Easiteach in presentation mode
const frozen = () => document.body.classList.contains('frozen');
function toUser(svg,evt){const p=svg.createSVGPoint();p.x=evt.clientX;p.y=evt.clientY;
  return p.matrixTransform(svg.getScreenCTM().inverse());}
const drag=new WeakMap();
const ink=new WeakMap();
const trag=new WeakMap();
const seek=new WeakMap();      // Audio-Balken: Ziehen spult (v0.47)
// ------------------------------------------- transformation switch (parameter)
// --transformation : objects that are not locked (None) may be rotated and scaled
//                    (corners = scale, knob = rotate); AllowRotation objects get
//                    a rotate knob INSTEAD of turning by the body.
const TRF = document.body.dataset.transformation === '1';
function passtGriffe(g){
  if(!g) return '';
    // ruler: own handles on the body, never scaling corners (fixed scale).
  if(g.dataset.ruler) return 'lineal';
  // drawing tools (set square, protractor, calliper, compass): always
  // rotate and scale. Without that a set square cannot be placed
  // (a protractor cannot be placed at all without it).
  if(g.dataset.werkzeug) return 'voll';
  const l = g.dataset.lock;
  if(TRF && l === 'None') return 'voll';
  if(TRF && l === 'AllowRotation') return 'dreh';
  return '';
}
// rewrite the transform: position + rotation about the centre + scaling about the
// centre (proportional -- one radial factor, no distortion).
function setObjTransform(g){
  const x=+g.dataset.x, y=+g.dataset.y;
  const rot=+(g.dataset.rot||0), s=+(g.dataset.skal||1);
  const cx=(+g.dataset.w||0)/2, cy=(+g.dataset.h||0)/2;
  let t = 'translate(' + x.toFixed(3) + ',' + y.toFixed(3) + ')';
  if(rot) t += ' rotate(' + rot.toFixed(2) + ',' + cx + ',' + cy + ')';
  if(s !== 1) t += ' translate(' + cx + ',' + cy + ') scale(' + s.toFixed(4) +
                   ') translate(' + (-cx) + ',' + (-cy) + ')';
  if(g.dataset.spiegel) t += g.dataset.spiegel;   // Reflection aus dem XML
  g.setAttribute('transform', t);
}
// AllowRotation: one step of turning by the body. The angle is counted step
// by step -- a difference of two atan2 values jumps at the +-180 degree seam.
function drehUm(st, svg, p){
  const a = Math.atan2(p.y - st.cy, p.x - st.cx) * 180 / Math.PI;
  let d = a - st.aLast;
  while(d > 180) d -= 360;
  while(d < -180) d += 360;
  st.aLast = a;
  st.rot += d;
  st.g.dataset.rot = st.rot.toFixed(2);
  setObjTransform(st.g);
  if(svg._aktiv === st.g) griffeRendern(svg, st.g);
}
// redraw the ruler scale after dragging the length. Logic and numbers
// identical to _ruler in the converter (50 px = 1 cm, zero point 34 px behind
// the edge, scale ends before the grip) -- the constants come from data-*.
function rulerSkala(g){
  const box = g.querySelector('.rskala'); if(!box) return;
  const w=+g.dataset.w, h=+g.dataset.h, x0=+g.dataset.x0, cm=+g.dataset.cm,
        gw=+g.dataset.gw, gr=+g.dataset.gr;
  const grenze = w - gw - gr - 6;
  let lin='', zif='', n=0;
  while(x0 + n*cm <= grenze){
    const xm = x0 + n*cm;
    for(let k=0; k<10; k++){
      const x = xm + k*cm/10;
      if(k && x > grenze) break;
      const ln = k===0 ? 21 : (k===5 ? 14 : 9);
      lin += '<line x1="'+x.toFixed(1)+'" y1="2" x2="'+x.toFixed(1)+'" y2="'+(2+ln)+'"/>'
           + '<line x1="'+x.toFixed(1)+'" y1="'+(h-2)+'" x2="'+x.toFixed(1)+'" y2="'+(h-2-ln)+'"/>';
    }
    zif += '<text x="'+xm.toFixed(1)+'" y="34">'+n+'</text>'
         + '<text x="'+xm.toFixed(1)+'" y="'+(h-20)+'">'+n+'</text>';
    n++;
  }
  box.innerHTML = '<g stroke="#3B4350" stroke-width="1.5" fill="none">'+lin+'</g>'
    + '<g fill="#2E3540" font-family="Arial,Helvetica,sans-serif" font-size="14"'
    + ' font-weight="bold" text-anchor="middle" style="user-select:none">'+zif+'</g>';
}
// ------------------------------------------------ ruler as a drawing aid
// The ruler is not only a measuring device: in Easiteach the pen runs
// along it (worksheet "draw the mirror axes with the ruler
// !"). If the pen is set down close to a LONG edge (the <Ruler>
// is a pill -- long edges are y=0 and y=h in the ruler system), the
// stroke runs parallel to that edge: sideways movement of the finger is
// projected onto the edge direction. The distance of the pen tip to the edge
// is kept -- the pen rests on the ruler, the tip touches the
// paper beside it; so the stroke lies where it was set down.
const RULER_NAEHE = 18;      // px (page unit); the ruler is 107 px high
function linealFuehrung(svg, p){
  let best = null;
  svg.querySelectorAll('g.obj[data-ruler]').forEach(g=>{
    const x=+g.dataset.x, y=+g.dataset.y, w=+g.dataset.w, h=+g.dataset.h;
    if(!isFinite(x)||!isFinite(y)||!isFinite(w)||!isFinite(h)||!w||!h) return;
    const rot=+(g.dataset.rot||0)*Math.PI/180;
    const ca=Math.cos(rot), sa=Math.sin(rot), cx=x+w/2, cy=y+h/2;
    const dx=p.x-cx, dy=p.y-cy;
    const lx = dx*ca + dy*sa + w/2;          // along the edge
    const ly = -dx*sa + dy*ca + h/2;         // quer zur Kante
    if(lx < 0 || lx > w) return;             // beside the body, not on it
    [0, h].forEach(rand=>{
      const d = Math.abs(ly - rand);
      if(d <= RULER_NAEHE && (!best || d < best.d))
        best = {d, rand, ca, sa, cx, cy, w, h, off: ly - rand};
    });
  });
  return best;
}
function linealPunkt(f, q){
  const dx=q.x-f.cx, dy=q.y-f.cy;
  const lx = dx*f.ca + dy*f.sa + f.w/2;      // position along the edge
  const ly = f.rand + f.off;                 // Querabstand vom Aufsetzen
  return {x: f.cx + (lx - f.w/2)*f.ca - (ly - f.h/2)*f.sa,
          y: f.cy + (lx - f.w/2)*f.sa + (ly - f.h/2)*f.ca};
}
// drawing aid on tool edges (set square): the same rule as
// with the ruler -- if the pen is set down close to an edge, the stroke runs
// PARALLEL to it and the cross distance is kept. The edges are in object
// coordinates; the maths is local (rotation/scaling of the object undone),
// so it also holds for a rotated triangle.
const WZ_NAEHE = 18;
const WZ_KANTEN = {
  geodreieck: (w, h) => [[[0, 0], [w, 0]],          // Hypotenuse
                         [[0, 0], [w / 2, h]],      // linker Schenkel
                         [[w, 0], [w / 2, h]]]      // rechter Schenkel
};
function wzLokal(g, p){
  const w = +g.dataset.w, h = +g.dataset.h;
  const s = +(g.dataset.skal || 1) || 1;
  const rot = (+(g.dataset.rot) || 0) * Math.PI / 180;
  const cx = +g.dataset.x + w / 2, cy = +g.dataset.y + h / 2;
  let dx = (p.x - cx) / s, dy = (p.y - cy) / s;
  const ca = Math.cos(-rot), sa = Math.sin(-rot);
  return {x: dx * ca - dy * sa + w / 2, y: dx * sa + dy * ca + h / 2,
          cx, cy, rot, s, w, h};
}
function wzFuehrung(svg, p){
  let best = null;
  svg.querySelectorAll('g.obj[data-werkzeug]').forEach(g=>{
    const bau = WZ_KANTEN[g.dataset.werkzeug];
    if(!bau) return;
    const t = wzLokal(g, p);
    for(const k of bau(t.w, t.h)){
      const ax = k[0][0], ay = k[0][1], bx = k[1][0], by = k[1][1];
      const vx = bx - ax, vy = by - ay, L2 = vx * vx + vy * vy || 1;
      let u = ((t.x - ax) * vx + (t.y - ay) * vy) / L2;
      u = Math.max(0, Math.min(1, u));
      const qx = ax + u * vx, qy = ay + u * vy;
      const d = Math.hypot(t.x - qx, t.y - qy);
      const L = Math.sqrt(L2);
      const nx = -vy / L, ny = vx / L;
      const off = (t.x - ax) * nx + (t.y - ay) * ny;
      if(d <= WZ_NAEHE && (!best || d < best.d))
        best = {d, a: [ax, ay], b: [bx, by], off, g, wz: true, t};
    }
  });
  return best;
}
function wzPunkt(f, p){
  const t = wzLokal(f.g, p);
  const vx = f.b[0] - f.a[0], vy = f.b[1] - f.a[1];
  const L = Math.hypot(vx, vy) || 1, ux = vx / L, uy = vy / L;
  const u = (t.x - f.a[0]) * ux + (t.y - f.a[1]) * uy;
  const nx = -uy, ny = ux;
  const lx = f.a[0] + ux * u + nx * f.off, ly = f.a[1] + uy * u + ny * f.off;
  const dx = (lx - t.w / 2) * t.s, dy = (ly - t.h / 2) * t.s;
  const ca = Math.cos(t.rot), sa = Math.sin(t.rot);
  return {x: t.cx + dx * ca - dy * sa, y: t.cy + dx * sa + dy * ca};
}

function _griff(tag, px, py, art){
  const el = document.createElementNS('http://www.w3.org/2000/svg', tag);
  if(tag === 'rect'){
    el.setAttribute('x', (Math.round((px-4.5)*10)/10));
    el.setAttribute('y', (Math.round((py-4.5)*10)/10));
    el.setAttribute('width', 9); el.setAttribute('height', 9);
  } else {
    el.setAttribute('cx', (Math.round(px*10)/10));
    el.setAttribute('cy', (Math.round(py*10)/10));
    el.setAttribute('r', 7);
  }
  el.setAttribute('data-griff', art);
  el.setAttribute('fill', '#FFFFFF');            // Inline -- unabhaengig vom Stylesheet
  el.setAttribute('stroke', '#1F7AC0');
  el.setAttribute('stroke-width', 2);
  el.style.cursor = 'crosshair';
  return el;
}
// draw handles into the overlay layer of the page. Coordinates in PAGE pixels,
// unrotated and unscaled -- this keeps the handle size constant.
function griffeRendern(svg, g){
  const eb = svg.querySelector('g.griffe'); if(!eb) return;
  eb.textContent = '';
  const art = passtGriffe(g);
  if(!art) return;
  if(art === 'lineal') return;   // Anfasser sitzen am Koerper (Symbolflaechen)
  const w=+g.dataset.w, h=+g.dataset.h, x=+g.dataset.x, y=+g.dataset.y;
  const rot=+(g.dataset.rot||0), s=+(g.dataset.skal||1);
  const cx=x+w/2, cy=y+h/2;
  const a = rot*Math.PI/180, ca=Math.cos(a), sa=Math.sin(a);
  const drehen = (lx,ly)=>[cx + (lx*ca - ly*sa), cy + (lx*sa + ly*ca)];
  if(art === 'voll'){
    [[-w/2,-h/2],[w/2,-h/2],[-w/2,h/2],[w/2,h/2]].forEach(e=>{
      const p = drehen(e[0]*s, e[1]*s);
      eb.appendChild(_griff('rect', p[0], p[1], 'skal'));
    });
  }
  const kn = drehen(0, -(h/2 + 16)*s);           // knob above the top edge
  eb.appendChild(_griff('circle', kn[0], kn[1], 'dreh'));
}

// ------------------------------------------------------------------- Modi
// Easiteach files contain tool icons as objects with
// <Behaviors><Tool Type="BluePen"/> or "PlayMode"/>. The initial access is
// always presentation mode.
let modus='play';
const distZug = new Map();   // laufender Mess-Zug (Modus 'dist')
const formZug = new Map();   // laufender Form-Zug (linie/rechteck/kreis)
document.body.dataset.mode='play';
// Tool bar in the BROWSER LANGUAGE: the label texts are not
// not in the format -- the converter must not prefer a language. Table
// de/en/fr/es, fallback English (neutral). Analogy to Easiteach: the
// program setting of the board PC decides, here: the browser PC.
const I18N={
 de:{notizen:'Notizen',radierer:'Radierer',stimme:'Stimme',
     liesmit:'Lies mit mir',wortbank:'Wortbank',
     stift:'Stift',distometer:'Distometer',praesentation:'Pr\u00e4sentation',
     sperren:'sperren',entsperren:'entsperren',vollbild:'Vollbild',
     vw_title:'Ergebnisse der Abstimmung',vw_nosession:'Keine Sitzung',
     vw_total:'Anzahl der Stimmen insgesamt',
     vw_hint:'Starttaste drücken, um mit der Abstimmung zu beginnen',
     vw_vote:'Jetzt abstimmen!',vw_pie:'Tortendiagramm',
     vw_bar:'Balkendiagramm',vw_table:'Tabelle',vw_results:'Ergebnisse',
     vw_pct:'% anzeigen',vw_answers:'Antworten anzeigen',
     vw_reset:'Diese Umfrage zurücksetzen',vw_settings:'Einstellungen',
     vw_full:'Vollbild',vw_handset:'Handapparat',vw_answer:'Abstimmung',
     vw_option:'Abstimmung',vw_count:'Anzahl',vw_start:'Start',
     vw_stop:'Stopp',vw_qtype:'Frage-Typ',vw_from:'1 bis',
     vw_froma:'A bis',vw_ok:'OK',vw_cancel:'Abbrechen',
     su_title:'Zeiteinstellungen',su_choose:'Wählen Sie unten einen Uhren-Typ',
     su_analog:'Analog',su_digital:'Digital',su_up:'Hochzählen',
     su_down:'Herunterzählen',su_stopat:'Stoppuhr stoppen um:',
     su_min:'Minuten',su_sek:'Sekunden',su_lcdmin:'MIN',su_lcdsek:'SEK',
     su_sound:'Wählen Sie einen Alarm Ton',su_note:'Tragen Sie unten eine Mitteilung ein.',
     su_listen:'Wiedergabe',su_msgdef:'Zeit ist abgelaufen!',
     su_ok:'OK',su_cancel:'Abbrechen',su_close:'Schließen',
     su_start:'Start/Stopp',su_reset:'Zurücksetzen',su_einst:'Zeiteinstellungen',
     su_snd_none:'Nichts',su_snd_tone:'Farbton',su_snd_horn:'Autohupe',
     su_snd_glass:'zerbrochenes Glas',su_snd_siren:'Sirene',
     cl_title:'Zeiteinstellungen',cl_type:'Wählen Sie einen Uhrtyp:',
     cl_chime:'einen Klang auswählen:',cl_play:'Wiedergabe',
     cl_zone:'Wählen Sie eine Zeitzone aus.:',cl_preview:'Vorschau:',
     cl_local:'Ortszeit',cl_analog:'Analog',
     cl_digital12:'Digital 12 Stunden',cl_digital24:'Digital 24 Stunden',
     cl_snd_none:'Nichts',cl_snd_siren:'Sirene',
     cl_snd_glass:'Zerbrochenes Glas',cl_snd_horn:'Autohupe',
     cl_einst:'Zeiteinstellungen',
     lm_zeigen:'Minutenblatt zeigen',lm_verbergen:'Minutenblatt verbergen',
     di_title:'Würfeleinstellungen',di_type:'Würfeltyp',
     di_zahlen6:'Zahlenwürfel (6 Seiten)',
     di_zahlen10:'Zahlenwürfel (10 Seiten)',di_brueche:'Brüche Würfel',
     di_symbole:'Mathematische Symbole',di_mehr:'Würfel hinzufügen',
     di_weniger:'Würfel entfernen',di_einst:'Würfeleinstellungen'},
 en:{notizen:'Notes',radierer:'Eraser',stimme:'Voice',
     liesmit:'Read with me',wortbank:'Word bank',
     stift:'Pen',distometer:'Distance',praesentation:'Presentation',
     sperren:'lock',entsperren:'unlock',vollbild:'Fullscreen',
     vw_title:'Voting results',vw_nosession:'No session',
     vw_total:'Total number of votes',
     vw_hint:'Press the Start button to begin voting',
     vw_vote:'Vote now!',vw_pie:'Pie chart',vw_bar:'Bar chart',
     vw_table:'Table',vw_results:'Results',vw_pct:'Show %',
     vw_answers:'Show answers',vw_reset:'Reset this poll',
     vw_settings:'Settings',vw_full:'Fullscreen',vw_handset:'Handset',
     vw_answer:'Vote',vw_option:'Option',vw_count:'Count',
     vw_start:'Start',vw_stop:'Stop',vw_qtype:'Question type',
     vw_from:'1 to',vw_froma:'A to',vw_ok:'OK',vw_cancel:'Cancel',
     su_title:'Timer Settings',su_choose:'Choose a clock type below',
     su_analog:'Analogue',su_digital:'Digital',su_up:'Count Up',
     su_down:'Count Down',su_stopat:'Stop timer at:',
     su_min:'Minutes',su_sek:'Seconds',su_lcdmin:'MIN',su_lcdsek:'SEC',
     su_sound:'Choose an alarm sound',
     su_note:'Type an alert message below',
     su_listen:'Listen',su_msgdef:"Time's up!",
     su_ok:'OK',su_cancel:'Cancel',su_close:'Close',
     su_start:'Start/Stop',su_reset:'Reset',su_einst:'Timer settings',
     su_snd_none:'None',su_snd_tone:'Tone',su_snd_horn:'Car horn',
     su_snd_glass:'Breaking glass',su_snd_siren:'Siren',
     cl_title:'Clock Settings',cl_type:'Choose a clock type:',
     cl_chime:'Choose a chime:',cl_play:'Listen',
     cl_zone:'Choose a time zone:',cl_preview:'Preview:',
     cl_local:'Local time',cl_analog:'Analogue',
     cl_digital12:'Digital 12 hour',cl_digital24:'Digital 24 hour',
     cl_snd_none:'None',cl_snd_siren:'Siren',
     cl_snd_glass:'Breaking glass',cl_snd_horn:'Car horn',
     cl_einst:'Clock settings',
     lm_zeigen:'Show minutes dial',lm_verbergen:'Hide minutes dial',
     di_title:'Dice settings',di_type:'Dice type',
     di_zahlen6:'Number dice (6 sides)',
     di_zahlen10:'Number dice (10 sides)',di_brueche:'Fraction dice',
     di_symbole:'Mathematical symbols',di_mehr:'Add a die',
     di_weniger:'Remove a die',di_einst:'Dice settings'},
 fr:{notizen:'Notes',radierer:'Gomme',stimme:'Voix',
     liesmit:'Lis avec moi',wortbank:'Banque de mots',
     sperren:'verrouiller',entsperren:'déverrouiller',vollbild:'Plein écran',
     vw_title:'Résultats du vote',vw_nosession:'Aucune session',
     vw_total:'Nombre total de votes',
     vw_hint:'Appuyez sur le bouton Démarrer pour commencer le vote',
     vw_vote:'Votez maintenant !',vw_pie:'Diagramme circulaire',
     vw_bar:'Diagramme à barres',vw_table:'Tableau',vw_results:'Résultats',
     vw_pct:'Afficher %',vw_answers:'Afficher les réponses',
     vw_reset:'Réinitialiser ce vote',vw_settings:'Paramètres',
     vw_full:'Plein écran',vw_handset:'Appareil',vw_answer:'Vote',
     vw_option:'Option',vw_count:'Nombre',vw_start:'Démarrer',
     vw_stop:'Arrêter',vw_qtype:'Type de question',vw_from:'1 à',
     vw_froma:'A à',vw_ok:'OK',vw_cancel:'Annuler',
     su_title:'Réglages du compteur',su_choose:'Choisir une horloge ci-dessous',
     su_analog:'Analogique',su_digital:'Numérique',su_up:'Compte',
     su_down:'Compte à rebours',su_stopat:'Arrêter le chronomètre à :',
     su_min:'Minutes',su_sek:'Secondes',su_lcdmin:'MIN',su_lcdsek:'SEC',
     su_sound:"Choisir le son de l'alarme",
     su_note:"Entrer un message d'alerte ci-dessous",
     su_listen:'Écouter',su_msgdef:"C'est l'heure !",
     su_ok:'OK',su_cancel:'Annuler',su_close:'Fermer',
     su_start:'Démarrer/Arrêter',su_reset:'Réinitialiser',
     su_einst:'Réglages du compteur',
     su_snd_none:'Aucun',su_snd_tone:'Ton',su_snd_horn:'Klaxon',
     su_snd_glass:'Verre brisé',su_snd_siren:'Sirène',
     cl_title:"Réglages de l'horloge",cl_type:"Choisir un type d'horloge :",
     cl_chime:'Choisir une sonnerie :',cl_play:'Écouter',
     cl_zone:'Choisissez un fuseau horaire :',cl_preview:'Aperçu :',
     cl_local:'Heure locale',cl_analog:'Analogique',
     cl_digital12:'Numérique 12 heures',cl_digital24:'Numérique 24 heures',
     cl_snd_none:'Aucun',cl_snd_siren:'Sirène',
     cl_snd_glass:'Verre brisé',cl_snd_horn:'Klaxon',
     cl_einst:"Réglages de l'horloge",
     lm_zeigen:'Afficher le cadran des minutes',
     lm_verbergen:'Masquer le cadran des minutes',
     di_title:'Réglages des dés',di_type:'Type de dé',
     di_zahlen6:'Dés à points (6 faces)',
     di_zahlen10:'Dés à points (10 faces)',di_brueche:'Dés à fractions',
     di_symbole:'Symboles mathématiques',di_mehr:'Ajouter un dé',
     di_weniger:'Retirer un dé',di_einst:'Réglages des dés'},
 es:{notizen:'Notas',radierer:'Borrador',stimme:'Voz',
     liesmit:'Lee conmigo',wortbank:'Banco de palabras',
     sperren:'bloquear',entsperren:'desbloquear',vollbild:'Pantalla completa',
     vw_title:'Resultados de la votación',vw_nosession:'Sin sesión',
     vw_total:'Número total de votos',
     vw_hint:'Pulse el botón Iniciar para comenzar la votación',
     vw_vote:'¡Voten ahora!',vw_pie:'Diagrama circular',
     vw_bar:'Diagrama de barras',vw_table:'Tabla',vw_results:'Resultados',
     vw_pct:'Mostrar %',vw_answers:'Mostrar respuestas',
     vw_reset:'Reiniciar esta encuesta',vw_settings:'Ajustes',
     vw_full:'Pantalla completa',vw_handset:'Mando',vw_answer:'Voto',
     vw_option:'Opción',vw_count:'Cantidad',vw_start:'Iniciar',
     vw_stop:'Detener',vw_qtype:'Tipo de pregunta',vw_from:'1 a',
     vw_froma:'A a',vw_ok:'OK',vw_cancel:'Cancelar',
     su_title:'Configuración del temporizador',
     su_choose:'Seleccionar tipo de reloj',
     su_analog:'Análogo',su_digital:'Digital',su_up:'Cuenta hacia delante',
     su_down:'Cuenta atrás',su_stopat:'Parar el cronómetro en:',
     su_min:'Minutos',su_sek:'Segundos',su_lcdmin:'MIN',su_lcdsek:'SEG',
     su_sound:'Seleccionar un sonido de alarma',
     su_note:'Escribe a continuación un mensaje de alerta',
     su_listen:'Escuchar',su_msgdef:'¡Se acabó el tiempo!',
     su_ok:'Aceptar',su_cancel:'Cancelar',su_close:'Cerrar',
     su_start:'Iniciar/Detener',su_reset:'Reiniciar',
     su_einst:'Configuración del temporizador',
     su_snd_none:'Ninguno',su_snd_tone:'Tono',su_snd_horn:'Bocina',
     su_snd_glass:'Vidrio roto',su_snd_siren:'Sirena',
     cl_title:'Configuración del reloj',
     cl_type:'Seleccionar un tipo de reloj:',
     cl_chime:'Seleccionar un sonido:',cl_play:'Escuchar',
     cl_zone:'Seleccione una zona horaria:',cl_preview:'Vista previa:',
     cl_local:'Hora local',cl_analog:'Análogo',
     cl_digital12:'Digital 12 horas',cl_digital24:'Digital 24 horas',
     cl_snd_none:'Ninguno',cl_snd_siren:'Sirena',
     cl_snd_glass:'Cristal roto',cl_snd_horn:'Bocina',
     cl_einst:'Configuración del reloj',
     lm_zeigen:'Mostrar la esfera de minutos',
     lm_verbergen:'Ocultar la esfera de minutos',
     di_title:'Ajustes de los dados',di_type:'Tipo de dado',
     di_zahlen6:'Dados de puntos (6 caras)',
     di_zahlen10:'Dados de puntos (10 caras)',di_brueche:'Dados de fracciones',
     di_symbole:'Símbolos matemáticos',di_mehr:'Añadir un dado',
     di_weniger:'Quitar un dado',di_einst:'Ajustes de los dados'}};
// UI language. Default stays the BROWSER language (Easiteach took the
// program setting of the board PC; here the browser on that PC plays that
// role). The converter can pin one of the four supported languages with
// `--lang`, e.g. to show an English worksheet from a German browser.
const UI_LANG_FIXED='__UI_LANG__';     // '', 'de', 'en', 'fr' or 'es'
let uiSprache='en';
function i18n(k){ return (I18N[uiSprache]||I18N.en)[k]; }
(function(){
  if(UI_LANG_FIXED && I18N[UI_LANG_FIXED]){
    uiSprache=UI_LANG_FIXED;             // pinned by the converter
  }else{
    const n=(navigator.language||'en').toLowerCase().split('-')[0];
    uiSprache=I18N[n] ? n : 'en';        // fallback English, no preference
  }
  // <html lang> follows the UI language: it drives hyphenation, font choice
  // and screen-reader pronunciation, so a hard-coded 'de' would be wrong in
  // every non-German build.
  document.documentElement.lang=uiSprache;
  const t=I18N[uiSprache];
  document.querySelectorAll('[data-i18n]').forEach(el=>{
    const w=t[el.dataset.i18n]; if(w) el.textContent=w;
  });
  // tooltips (button labels of the voting widget)
  document.querySelectorAll('[data-i18n-title]').forEach(el=>{
    const w=t[el.dataset.i18nTitle]; if(w) el.title=w;
  });
})();
// eraser: removes handwriting points within a radius (stroke-splitting).
// eraser: CUT strokes out of the circle and split the remains into their OWN
// strokes. Deleting points only was not enough:
//   * the ENDS visibly shortened -> looked as if erased,
//   * the MIDDLE was spanned: the path ran straight through the
//     eraser point -> the stroke smeared instead of showing a gap,
//   * and if the stored points were further apart than 2r,
//     nothing at all was removed in the middle.
// (T and l could be erased, the o in the middle not;
//  the deformation was a separate problem.)
function pfadD(pts){
  return 'M' + pts.map(q=>q[0].toFixed(2)+','+q[1].toFixed(2)).join(' L');
}
// pen colour: converter default; the file's pen icon can
// override it via data-mine (nib of the icon).
const STIFT_STANDARD='#1F5FBF';
let stiftFarbe=STIFT_STANDARD;
// highlighter and fill: the colour comes from the tool icon
// (data-marke / data-fuellfarbe, derived from the type name).
let markerFarbe='#ff5fa2';
let fuellFarbe='#d40000';
// ---------------------------------------------------------------- shape recognition
// ShapeRecognition: a rough stroke becomes a clean shape, purely geometric:
//   1. Is the stroke closed (end close to the start)?
//   2. Count the corners (Ramer-Douglas-Peucker).
//   3. Round (distance to the centre hardly varies) -> ellipse, otherwise the
//      polygon of the detected corners (3 = triangle, 4 = quadrilateral ...).
// Not closed and straight -> line; everything else stays a stroke.
function rdp(pts, eps){
  if(pts.length < 3) return pts.slice();
  const behalten = new Array(pts.length).fill(false);
  behalten[0] = behalten[pts.length-1] = true;
  const stapel = [[0, pts.length-1]];
  while(stapel.length){
    const pa = stapel.pop(), a = pa[0], b = pa[1];
    const A = pts[a], B = pts[b];
    const dx = B[0]-A[0], dy = B[1]-A[1], len = Math.hypot(dx,dy) || 1e-6;
    let weit = -1, wd = eps;
    for(let i=a+1;i<b;i++){
      const d = Math.abs((pts[i][0]-A[0])*dy - (pts[i][1]-A[1])*dx)/len;
      if(d > wd){ wd = d; weit = i; }
    }
    if(weit >= 0){ behalten[weit] = true; stapel.push([a,weit]); stapel.push([weit,b]); }
  }
  return pts.filter((p,i)=>behalten[i]);
}
function formPunkte(pts){
  return pts.map(p=>p[0].toFixed(2)+','+p[1].toFixed(2)).join(' ');
}
// which area does the finger mean when filling? NOT via evt.target --
// a shape without fill (fill="none", the normal case in Easiteach) is
// transparent inside, the click would go through to the page.
// Therefore check geometrically: topmost shape whose area contains the point.
function fuellZiel(svg, evt){
  const pt = svg.createSVGPoint();
  pt.x = evt.clientX; pt.y = evt.clientY;
  const kand = [].slice.call(
    svg.querySelectorAll('polygon,path,rect,ellipse,circle'))
    .filter(e=>!e.closest('defs') && !e.classList.contains('pflaeche'));
  for(let i=kand.length-1; i>=0; i--){
    const el = kand[i], ctm = el.getScreenCTM();
    if(!ctm || !el.isPointInFill) continue;
    const q = pt.matrixTransform(ctm.inverse());
    try{ if(el.isPointInFill(q)) return el; }catch(e){}
  }
  return null;
}
// closed stroke: first and last point are the same -- then
// rdp() returns NOTHING (the reference line has length 0, every distance is 0).
// Therefore split at the FARTHEST point and simplify both halves.
function rdpRing(pts, eps){
  let imax = 0, dmax = -1;
  for(let i=0;i<pts.length;i++){
    const d = Math.hypot(pts[i][0]-pts[0][0], pts[i][1]-pts[0][1]);
    if(d > dmax){ dmax = d; imax = i; }
  }
  if(imax < 1 || imax >= pts.length-1) return rdp(pts, eps);
  const a = rdp(pts.slice(0, imax+1), eps);
  const b = rdp(pts.slice(imax), eps);
  return a.concat(b.slice(1));
}
function erkennen(svg, path){
  const NS = 'http://www.w3.org/2000/svg';
  const pts = (path._punkte || []).slice();
  if(pts.length < 10) return;
  const xs = pts.map(p=>p[0]), ys = pts.map(p=>p[1]);
  const x0 = Math.min.apply(null,xs), x1 = Math.max.apply(null,xs);
  const y0 = Math.min.apply(null,ys), y1 = Math.max.apply(null,ys);
  const bw = x1-x0, bh = y1-y0, diag = Math.hypot(bw,bh);
  if(diag < 24) return;                       // zu klein fuer eine Form
  const A = pts[0], B = pts[pts.length-1];
  const zu = Math.hypot(B[0]-A[0], B[1]-A[1]) < 0.32*diag;
  let neu = null;
  if(!zu){
    const g = rdp(pts, Math.max(2, diag*0.03));
    if(g.length === 2){
      neu = document.createElementNS(NS,'line');
      neu.setAttribute('x1',g[0][0].toFixed(2)); neu.setAttribute('y1',g[0][1].toFixed(2));
      neu.setAttribute('x2',g[1][0].toFixed(2)); neu.setAttribute('y2',g[1][1].toFixed(2));
    }
  } else {
    const cx = (x0+x1)/2, cy = (y0+y1)/2;
    const rs = pts.map(p=>Math.hypot(p[0]-cx, p[1]-cy));
    const rmax = Math.max.apply(null,rs), rmin = Math.min.apply(null,rs);
    // "round" means: the distance to the centre hardly varies. A circle lies
    // below 0.1; a square at ~0.35 (corner vs edge midpoint), a triangle
    // above that. Hence the threshold 0.26 -- together with the corner count.
    const rund = (rmax-rmin)/(((rmax+rmin)/2) || 1);
    const ecken = rdpRing(pts, Math.max(3, diag*0.055));
    if(ecken.length > 1
       && Math.hypot(ecken[ecken.length-1][0]-ecken[0][0],
                     ecken[ecken.length-1][1]-ecken[0][1]) < 0.05*diag) ecken.pop();
    if(rund < 0.12 || (rund < 0.26 && ecken.length >= 5)){
      neu = document.createElementNS(NS,'ellipse');
      neu.setAttribute('cx',cx.toFixed(2)); neu.setAttribute('cy',cy.toFixed(2));
      neu.setAttribute('rx',(bw/2).toFixed(2)); neu.setAttribute('ry',(bh/2).toFixed(2));
    } else if(ecken.length >= 3 && ecken.length <= 10){
      neu = document.createElementNS(NS,'polygon');
      neu.setAttribute('points', formPunkte(ecken));
    } else {
      return;                                 // unklar -> Strich bleibt
    }
  }
  if(!neu) return;
  neu.setAttribute('fill','none');
  neu.setAttribute('stroke', path.getAttribute('stroke') || stiftFarbe);
  neu.setAttribute('stroke-width', path.getAttribute('stroke-width') || '3.5');
  neu.setAttribute('stroke-linecap','round');
  neu.setAttribute('stroke-linejoin','round');
  const op = path.getAttribute('opacity');
  if(op) neu.setAttribute('opacity', op);
  neu.dataset.erkannt = neu.tagName;
  path.parentNode.insertBefore(neu, path);
  path.remove();
  svg.dataset.erkannt = (+svg.dataset.erkannt || 0) + 1;
}
// finish a shape stroke: drop a mis-click (under 6 px), otherwise set the size
// -- data-w/data-h are needed by the handles and by dragging.
function formFertig(z){
  if(z.art === 'linie'){
    const L = Math.hypot(+z.geo.getAttribute('x2')||0, +z.geo.getAttribute('y2')||0);
    if(L < 6){ z.g.remove(); return; }
    z.g.dataset.w = L; z.g.dataset.h = 0;
    return;
  }
  const w = parseFloat(z.g.dataset.w)||0, h = parseFloat(z.g.dataset.h)||0;
  if(w < 6 || h < 6){ z.g.remove(); return; }
}
// ---------------------------------------------------------------- protractor
// InternalAngleMode: set the vertex, pull two legs -- in between an
// arc with the degree value (box as with the Distometer). Two strokes:
//   1. Zug: Scheitel -> erster Schenkel
//   2nd stroke: (any) -> second leg, then the angle stands
const winkelZug = new Map();
const WINKEL_FARBE = '#d40000';

function winkelNeu(svg, p){
  const NS = 'http://www.w3.org/2000/svg';
  const g = document.createElementNS(NS, 'g');
  g.setAttribute('class', 'obj');
  g.dataset.lock = 'None';
  g.dataset.neu = 'winkel';
  g.dataset.x = p.x; g.dataset.y = p.y;
  g.setAttribute('transform',
    `translate(${p.x.toFixed(3)},${p.y.toFixed(3)})`);
  svg.appendChild(g);
  return g;
}
function winkelSchenkel(g){
  const NS = 'http://www.w3.org/2000/svg';
  const l = document.createElementNS(NS, 'line');
  l.setAttribute('x1','0'); l.setAttribute('y1','0');
  l.setAttribute('x2','0'); l.setAttribute('y2','0');
  l.setAttribute('stroke', WINKEL_FARBE);
  l.setAttribute('stroke-width','3');
  l.setAttribute('stroke-linecap','round');
  g.appendChild(l);
  return l;
}
function winkelFertig(svg, wz){
  const NS = 'http://www.w3.org/2000/svg';
  const v1 = [wz.p1.x - wz.scheitel.x, wz.p1.y - wz.scheitel.y];
  const v2 = [wz.p2.x - wz.scheitel.x, wz.p2.y - wz.scheitel.y];
  const l1 = Math.hypot(v1[0], v1[1]), l2 = Math.hypot(v2[0], v2[1]);
  if(l1 < 12 || l2 < 12){ wz.g.remove(); return; }   // Fehlklick
  const a1 = Math.atan2(v1[1], v1[0]), a2 = Math.atan2(v2[1], v2[0]);
  let d = a2 - a1;
  while(d <= -Math.PI) d += 2*Math.PI;
  while(d > Math.PI) d -= 2*Math.PI;
  const grad = Math.abs(d) * 180 / Math.PI;
  const r = Math.max(18, Math.min(60, Math.min(l1, l2) * 0.35));
  const s1 = [Math.cos(a1)*r, Math.sin(a1)*r];
  const s2 = [Math.cos(a2)*r, Math.sin(a2)*r];
  const bogen = document.createElementNS(NS, 'path');
  bogen.setAttribute('d', 'M' + s1[0].toFixed(2) + ',' + s1[1].toFixed(2)
    + ' A' + r.toFixed(2) + ',' + r.toFixed(2) + ' 0 0 ' + (d > 0 ? 1 : 0)
    + ' ' + s2[0].toFixed(2) + ',' + s2[1].toFixed(2));
  bogen.setAttribute('fill','none');
  bogen.setAttribute('stroke', WINKEL_FARBE);
  bogen.setAttribute('stroke-width','2');
  wz.g.appendChild(bogen);
  // degree value in the box on the bisector (like the Distometer value)
  const m = a1 + d/2, lx = Math.cos(m)*(r+26), ly = Math.sin(m)*(r+26);
  const txt = Math.round(grad) + '\u00b0';
  const lab = document.createElementNS(NS,'g');
  lab.setAttribute('class','winkellabel');
  const rr = document.createElementNS(NS,'rect');
  rr.setAttribute('fill','#ffffff'); rr.setAttribute('stroke','#9a9a9a');
  rr.setAttribute('stroke-width','1');
  const bh = 26, bw = 0.58*18*txt.length + 14;
  rr.setAttribute('x',(lx-bw/2).toFixed(2)); rr.setAttribute('y',(ly-bh/2).toFixed(2));
  rr.setAttribute('width',bw.toFixed(2)); rr.setAttribute('height',bh);
  const tt = document.createElementNS(NS,'text');
  tt.setAttribute('x',lx.toFixed(2)); tt.setAttribute('y',ly.toFixed(2));
  tt.setAttribute('text-anchor','middle');
  tt.setAttribute('dominant-baseline','central');
  tt.setAttribute('font-family','Arial,Helvetica,sans-serif');
  tt.setAttribute('font-size','18');
  tt.setAttribute('fill','#000000');
  tt.textContent = txt;
  lab.appendChild(rr); lab.appendChild(tt);
  wz.g.appendChild(lab);
  wz.g.dataset.winkel = grad.toFixed(1);
  wz.g.dataset.w = (2*r+60).toFixed(1);
  wz.g.dataset.h = (2*r+60).toFixed(1);
}
function neuerPfad(vorlage){
  // Erasing splits strokes: the remains must keep the colour of the
  // ORIGINAL (otherwise a black stroke turns
  // blue while erasing) -- so take the style from the template.
  const q = document.createElementNS('http://www.w3.org/2000/svg','path');
  q.setAttribute('fill','none');
  q.setAttribute('stroke',(vorlage && vorlage.getAttribute('stroke')) || STIFT_STANDARD);
  q.setAttribute('stroke-width',(vorlage && vorlage.getAttribute('stroke-width')) || '3.5');
  q.setAttribute('stroke-linecap','round');
  q.setAttribute('stroke-linejoin','round');
  return q;
}
function schneideAb(pts, c, r){
  // returns the pieces lying outside the circle in
  // drawing direction -- with computed intersections at the circle boundary,
  // so the edges of the gap end cleanly and no piece is missing.
  const drin = a => Math.hypot(a[0]-c.x, a[1]-c.y) <= r;
  const stuecke = [];
  let cur = [];
  let getroffen = false;
  const schliesse = ()=>{ if(cur.length >= 2) stuecke.push(cur); cur = []; };
  const begrenze = t => Math.max(0, Math.min(1, t));
  for(let i = 0; i < pts.length - 1; i++){
    const a = pts[i], b = pts[i+1];
    const vx = b[0]-a[0], vy = b[1]-a[1], l2 = vx*vx + vy*vy;
    // projection without limit: check the LINE first (not the segment),
    // otherwise a point approaching radially is missed.
    const t0 = l2 ? ((c.x-a[0])*vx + (c.y-a[1])*vy) / l2 : 0;
    const d  = l2 ? Math.hypot(a[0]+t0*vx-c.x, a[1]+t0*vy-c.y)
                  : Math.hypot(a[0]-c.x, a[1]-c.y);
    let t1 = null, t2 = null;
    if(l2 > 0 && d < r){
      const dt = Math.sqrt(r*r - d*d) / Math.sqrt(l2);
      t1 = t0 - dt; t2 = t0 + dt;
    }
    const kreuzt = (t2 !== null && t2 > 0 && t1 < 1);
    if(!kreuzt){
      if(!drin(a)) cur.push(a);
      continue;
    }
    getroffen = true;
    if(!drin(a)){
      cur.push(a);
      cur.push([a[0] + begrenze(t1)*vx, a[1] + begrenze(t1)*vy]);
    }
    schliesse();                       // the sector drops out here
    if(!drin(b)){
      cur = [[a[0] + begrenze(t2)*vx, a[1] + begrenze(t2)*vy]];
    }
  }
  const letzte = pts[pts.length-1];
  if(!drin(letzte)) cur.push(letzte);
  if(cur.length >= 2) stuecke.push(cur);
  return {stuecke, getroffen};
}
function eraseAt(svg, p){
  const layer = svg.querySelector('g.ink'); if(!layer) return;
  const r = 14;
  const neu = [];
  [...layer.querySelectorAll('path')].forEach(path=>{
    const pts = path._punkte; if(!pts || !pts.length) return;
    if(pts.length === 1){
      // a single point is invisible (only 'M x,y') -- gone when hit
      if(Math.hypot(pts[0][0]-p.x, pts[0][1]-p.y) <= r) path.remove();
      return;
    }
    const res = schneideAb(pts, p, r);
    if(!res.getroffen) return;
    if(!res.stuecke.length){ path.remove(); return; }
    res.stuecke.forEach((s, i)=>{
      const ziel = i === 0 ? path : neuerPfad(path);
      ziel._punkte = s;
      ziel.setAttribute('d', pfadD(s));
      if(i > 0) neu.push(ziel);
    });
  });
  neu.forEach(q=>layer.appendChild(q));   // only AFTER the loop (no mutation inside forEach)
}

// All operating patterns a tool icon can switch. What is missing here
// is deliberately not built (spotlight, curtain, text, gradient ...) -- the
// catalogue `one sample` names them, the decision is still open.
const MODI=['play','pen','marker','erase','tts','dist','read',
            'linie','rechteck','kreis','erkennung','fuellen',
            'spotlight','vorhang','winkel','text','cloze','delete'];
function setModus(m){
  const alt=modus;
  modus=MODI.includes(m)?m:'play';
  document.body.dataset.mode=modus;
  document.querySelectorAll('[data-tool]').forEach(t=>{
    const aktiv = t.dataset.tool.split(';').includes(modus);
    t.classList.toggle('aktiv', aktiv);
  });
  document.querySelectorAll('[data-cmd="pen"]').forEach(b=>{
    b.classList.toggle('aktiv', modus==='pen'); });
  document.querySelectorAll('[data-cmd="dist"]').forEach(b=>{
    b.classList.toggle('aktiv', modus==='dist'); });
  document.querySelectorAll('[data-cmd="erase"]').forEach(b=>{
    b.classList.toggle('aktiv', modus==='erase');
  });
  document.querySelectorAll('[data-cmd="read"]').forEach(b=>{
    b.classList.toggle('aktiv', modus==='read');
  });
  // read with me: on switching on, put the mark on the FIRST word; on
  // switching off (also by another mouse tool) remove the mark.
  if(modus==='read'){
    const svg=svgAktiv();
    if(svg){ lmBauen(svg); lmSammeln(svg); lmMark(0); }
  } else if(alt==='read'){ lmAus(); }
  // torch and curtain are OVERLAYS: they belong to the mode,
  // not to the file. On switching off (also by another tool)
  // they vanish completely -- none of it is stored.
  const sv = svgAktiv();
  if(sv){
    if(modus==='spotlight'||modus==='vorhang') ueberSetzen(sv, modus);
    else ueberWeg(sv);
    // empty text fields (CreateText) do not belong in the file: on
    // leaving the text tool they go, written ones stay.
    if(modus !== 'text'){
      sv.querySelectorAll('g.obj[data-neu="text"]').forEach(el=>{
        const d = el.querySelector('.neutext');
        if(!d || !d.textContent.trim()) el.remove();
      });
    }
    // a half-finished angle (only one leg) does not belong in the file.
    if(modus !== 'winkel'){
      const wz = winkelZug.get(sv);
      if(wz){ if(wz.g && wz.g.parentNode) wz.g.remove(); winkelZug.delete(sv); }
    }
  }
}

// speech output (TextToSpeechMode of the file): ONE textbox = ONE call
// (the Easiteach function "text of the clicked unit"). The language
// comes from the setting of the file (data-tts-lang) -- the text code
// does not decide that (xml:lang is the GUI language of Easiteach).
let ttsWahl='';                            // gewaehlte Stimme (Name)
function ttsMerkung(){
  try{ return localStorage.getItem('tts-stimme') || ''; }catch(e){ return ''; }
}
try{ ttsWahl = ttsMerkung(); }catch(e){}
function sprich(text){
  if(!('speechSynthesis' in window)) return;
  try{
    speechSynthesis.cancel();                 // read only the last answer
    const u = new SpeechSynthesisUtterance(text);
    const stimmen = speechSynthesis.getVoices() || [];
    const wahl = ttsWahl || ttsMerkung();
    const v = stimmen.find(s=>s.name===wahl)
      || (document.body.dataset.ttsLang ? stimmen.find(s=>(s.lang||'')
            .toLowerCase().startsWith(document.body.dataset.ttsLang.toLowerCase()))
          : null);
    if(v){
      // assign real voices from getVoices(); a failure (foreign object)
      // must not swallow the output -- the language then applies via u.lang.
      try{ u.voice = v; }catch(e){}
      if(v.lang) u.lang = v.lang;
    }
    else if(document.body.dataset.ttsLang){ u.lang=document.body.dataset.ttsLang; }
    speechSynthesis.speak(u);
  }catch(e){}
}

// language choice at the bottom of the bar (GUI replacement like the eraser):
// ALL voices of the PC, the choice takes effect immediately and is remembered in the browser
// (localStorage). The file stays a single, passable-on file --
// on another PC the memory does not exist, then data-tts-lang applies as
// Vorauswahl (Easiteach-Analogie: Programmeinstellung am Tafel-PC).
(function(){
  const sel = document.querySelector('[data-tts-wahl]');
  if(!sel || !('speechSynthesis' in window)) return;
  const fuellen = ()=>{
    const stimmen = speechSynthesis.getVoices() || [];
    if(!stimmen.length) return;              // Chrome meldet Stimmen spaeter
    const wahl = ttsWahl || ttsMerkung();
    sel.textContent = '';
    stimmen.forEach(s=>{
      const o = document.createElement('option');
      o.value = s.name; o.textContent = s.name + ' (' + s.lang + ')';
      sel.appendChild(o);
    });
    const ziel = stimmen.find(s=>s.name===wahl)
      || (document.body.dataset.ttsLang ? stimmen.find(s=>(s.lang||'')
            .toLowerCase().startsWith(document.body.dataset.ttsLang.toLowerCase()))
          : null);
    if(ziel) sel.value = ziel.name;
  };
  fuellen();
  try{ speechSynthesis.addEventListener('voiceschanged', fuellen); }catch(e){}
  sel.addEventListener('change', ()=>{
    ttsWahl = sel.value;
    try{ localStorage.setItem('tts-stimme', sel.value); }catch(e){}
  });
})();

// ------------------------------------------------- read with me (ReadWithMe)
// Easiteach counts it among the language tools ("text to speech, cloze tool,
// ..., word wallet, read with me"). It does NOT read aloud: it sets a reading mark,
// which jumps from word to word -- for choral reading (every tap on an
// empty spot moves the mark to the
// next word to read; click on a word and the next mark lands there
// "). The mark lifts the word slightly.
let lmListe=[], lmIdx=-1;
function svgAktiv(){
  const p=document.querySelector('.page.active') || document.querySelector('.page');
  return p ? p.querySelector('svg') : null;
}

// ------------------------------------------------------- overlays (GUI)
// SpotlightMode (torch) and CurtainMode (curtain) are tools of the
// Easiteach GUI, NOT objects of the file: they lie over the page and
// vanish completely when switched off. None of it is stored.
// The torch is a BLACK, OPAQUE
// cover -- only the circular opening reveals the view; it is moved
// by dragging (hold the mouse + move / touch), whether one grabs the hole or
// the black area. The curtain is GREY and can be pulled in ANY
// direction; pulled fully aside, it closes itself. Both
// close with ESC.
// Two dimensions are SET, not measured: light circle 110 px radius, curtain
// mittelgrau.
const UEBER = new WeakMap();          // svg -> {art, g, loch|tuch, x, y}
const SPOT_R = 110;
const SPOT_RAND = 14;                 // edge zone in page px: this is where you drag the size
const VORHANG_FARBE = '#808080';
const vorZug = new Map();             // laufender Vorhang-Zug
const spotZug = new Map();            // laufender Taschenlampen-Zug

function ueberWeg(svg){
  const u = svg && UEBER.get(svg);
  if(u && u.g && u.g.parentNode) u.g.remove();
  if(svg) UEBER.delete(svg);
}
function ueberSetzen(svg, art){
  const u = UEBER.get(svg);
  if(u && u.art === art) return;      // already there
  ueberWeg(svg);
  const NS = 'http://www.w3.org/2000/svg';
  const vb = svg.viewBox.baseVal || {width:1024, height:576};
  const W = vb.width || 1024, H = vb.height || 576;
  const g = document.createElementNS(NS, 'g');
  g.setAttribute('class', 'ueber');
  g.dataset.ueber = art;
  if(art === 'spotlight'){
    // dark area with a hole: the hole is a mask so the edge
    // stays soft and the page below runs on untouched.
    const mid = 'spot' + Math.random().toString(36).slice(2, 8);
    const defs = document.createElementNS(NS, 'defs');
    const mask = document.createElementNS(NS, 'mask');
    mask.setAttribute('id', mid);
    mask.setAttribute('maskUnits', 'userSpaceOnUse');
    mask.setAttribute('x', '0'); mask.setAttribute('y', '0');
    mask.setAttribute('width', String(W)); mask.setAttribute('height', String(H));
    const weiss = document.createElementNS(NS, 'rect');
    weiss.setAttribute('x', '0'); weiss.setAttribute('y', '0');
    weiss.setAttribute('width', String(W)); weiss.setAttribute('height', String(H));
    weiss.setAttribute('fill', '#ffffff');
    const loch = document.createElementNS(NS, 'circle');
    loch.setAttribute('cx', String(W / 2)); loch.setAttribute('cy', String(H / 2));
    loch.setAttribute('r', String(SPOT_R));
    loch.setAttribute('fill', '#000000');
    mask.appendChild(weiss); mask.appendChild(loch);
    defs.appendChild(mask);
    const dunkel = document.createElementNS(NS, 'rect');
    dunkel.setAttribute('x', '0'); dunkel.setAttribute('y', '0');
    dunkel.setAttribute('width', String(W)); dunkel.setAttribute('height', String(H));
    dunkel.setAttribute('fill', '#000000');   // undurchlaessig: kein fill-opacity
    dunkel.setAttribute('mask', 'url(#' + mid + ')');
    g.appendChild(defs); g.appendChild(dunkel);
    UEBER.set(svg, {art: art, g: g, loch: loch});
  } else {
    // curtain: a cloth as wide as the page. Dragging shifts it -- to the left
    // it frees the right side, to the right the left (x runs from
    // -W to +W, outside it covers nothing).
    const tuch = document.createElementNS(NS, 'rect');
    tuch.setAttribute('x', '0'); tuch.setAttribute('y', '0');
    tuch.setAttribute('width', String(W)); tuch.setAttribute('height', String(H));
    tuch.setAttribute('fill', VORHANG_FARBE);
    g.appendChild(tuch);
    UEBER.set(svg, {art: art, g: g, tuch: tuch, x: 0, y: 0});
  }
  svg.appendChild(g);
}
function lmBauen(svg){
  if(!svg || svg.dataset.lmfertig) return;
  svg.querySelectorAll('g.obj[data-liesmit] foreignObject').forEach(box=>{
    const w=document.createTreeWalker(box, NodeFilter.SHOW_TEXT);
    const knoten=[]; while(w.nextNode()) knoten.push(w.currentNode);
    knoten.forEach(k=>{
      const t0=k.nodeValue;
      if(!t0 || !/\\S/.test(t0)) return;
      const f=document.createDocumentFragment();
      t0.split(/(\\s+)/).forEach(t=>{
        if(!t) return;
        if(!/\\S/.test(t)){ f.appendChild(document.createTextNode(t)); return; }
        const s=document.createElement('span');
        s.className='lm-wort'; s.textContent=t; f.appendChild(s);
      });
      k.parentNode.replaceChild(f,k);
    });
  });
  svg.dataset.lmfertig='1';
}
function lmSammeln(svg){
  lmListe = svg ? [...svg.querySelectorAll('g.obj[data-liesmit] .lm-wort')] : [];
  lmIdx=-1;
}
function lmMark(i){
  if(!lmListe.length) return;
  // No wrap-around: at the last word the mark stays (otherwise one could not
  // tell whether one is at the end or back at the start).
  lmIdx = Math.max(0, Math.min(i, lmListe.length-1));
  lmListe.forEach(w=>w.classList.remove('lm-aktiv'));
  lmListe[lmIdx].classList.add('lm-aktiv');
}
function lmAus(){ lmListe.forEach(w=>w.classList.remove('lm-aktiv')); lmIdx=-1; }

// ---------------------------------------------------------------- Wortbank
// Easiteach: the words lie in their own box in RANDOM ORDER and
// are dragged into the gaps. Here the box is a movable rectangle
// (HTML above the page) -- in the XML the word bank has no geometry, it is
// therefore no page content. Dragging runs via pointer events, not via
// HTML5 drag and drop: that does not work on boards/fingers.
const wb=document.getElementById('wortbank');
let wbZug=null, wbGeist=null;
function wbSeiteAktiv(){
  return document.querySelector('.page.active') || document.querySelector('.page');
}
function wbOeffnen(){
  if(!wb) return;
  const p=wbSeiteAktiv(); if(!p) return;
  const woerter=(p.dataset.wortbank||'').split('|').filter(Boolean);
  if(!woerter.length) return;
  const kasten=wb.querySelector('.wb-inhalt');
  kasten.textContent='';
  const w=woerter.slice();                       // Fisher-Yates: jedes Oeffnen neu
  for(let i=w.length-1;i>0;i--){
    const j=Math.floor(Math.random()*(i+1));
    const t=w[i]; w[i]=w[j]; w[j]=t;
  }
  w.forEach(t=>{
    const s=document.createElement('span');
    s.className='wb-wort'; s.textContent=t; s.dataset.wort=t;
    kasten.appendChild(s);
  });
  wb.hidden=false;
  wb.dataset.seite=p.dataset.page;
}
function wbSchliessen(){ if(wb) wb.hidden=true; }
function wbZiel(x,y){
  const e=document.elementFromPoint(x,y);
  const treffer=e && e.closest ? e.closest('.luecke') : null;
  if(treffer) return treffer;
  // tolerance: the gap is only a thin line. Whoever lands just beside it
  // lets go (board/finger rarely hit exactly) still means it --
  // so the nearest within 24 px is taken.
  const p=wbSeiteAktiv(); if(!p) return null;
  let best=null, bd=24;
  p.querySelectorAll('.luecke').forEach(l=>{
    const r=l.getBoundingClientRect();
    const dx=Math.max(r.left-x, 0, x-r.right);
    const dy=Math.max(r.top-y, 0, y-r.bottom);
    const d=Math.sqrt(dx*dx+dy*dy);
    if(d<bd){ bd=d; best=l; }
  });
  return best;
}
// ALWAYS clear the remains of dragging (ghost, mark). Before, the
// "ghost" stayed on the page as a zombie when the pointerup did not reach the box
// ankam.
function geistWeg(){
  if(wbGeist){ wbGeist.remove(); wbGeist=null; }
  document.querySelectorAll('.wb-geist').forEach(e=>e.remove());
  document.querySelectorAll('.wb-wort.zieht').forEach(e=>e.classList.remove('zieht'));
}
if(wb){
  wb.addEventListener('pointerdown',evt=>{
    if(evt.target.closest('.wb-zu')){ wbSchliessen(); evt.preventDefault(); return; }
    const kopf=evt.target.closest('.wb-kopf');
    if(kopf){
      evt.preventDefault();
      const r=wb.getBoundingClientRect();
      wb.style.transform='none';
      wb.style.left=r.left+'px'; wb.style.top=r.top+'px'; wb.style.bottom='auto';
      wbZug={art:'fenster',dx:evt.clientX-r.left,dy:evt.clientY-r.top};
      try{ wb.setPointerCapture(evt.pointerId); }catch(e){}
      return;
    }
    const wort=evt.target.closest('.wb-wort');
    if(wort){
      evt.preventDefault();
      wbGeist=document.createElement('div');
      wbGeist.className='wb-geist'; wbGeist.textContent=wort.dataset.wort;
      wbGeist.style.left=evt.clientX+'px'; wbGeist.style.top=evt.clientY+'px';
      document.body.appendChild(wbGeist);
      wort.classList.add('zieht');
      wbZug={art:'wort',wort:wort};
      try{ wb.setPointerCapture(evt.pointerId); }catch(e){}
    }
  });
  // move and release on the WINDOW, not on the box: if one releases over the
  // page -- or setPointerCapture fails --, the pointerup did not reach
  // never reached the box and the ghost stayed behind (zombie).
  window.addEventListener('pointermove',evt=>{
    if(!wbZug) return;
    evt.preventDefault();
    if(wbZug.art==='fenster'){
      wb.style.left=(evt.clientX-wbZug.dx)+'px';
      wb.style.top=(evt.clientY-wbZug.dy)+'px';
    } else if(wbGeist){
      wbGeist.style.left=evt.clientX+'px'; wbGeist.style.top=evt.clientY+'px';
    }
  }, true);
  const loslassen=evt=>{
    if(!wbZug){ geistWeg(); return; }
    const z=wbZug; wbZug=null;
    geistWeg();
    if(z.art!=='wort') return;        // Fenster verschieben: nichts einsetzen
    const ziel=wbZiel(evt.clientX,evt.clientY);
    // No answer check: Easiteach accepts ANY assignment. Placed or beside
    // the target -> the word stays in the box. Otherwise insert it and fit
    // the gap to the word width -- the surrounding text shifts by that
    // amount.
    if(!ziel || ziel.classList.contains('hat-wort')) return;
    const wort=z.wort.dataset.wort;
    ziel.textContent=wort;
    ziel.classList.add('hat-wort');
    z.wort.remove();
  };
  window.addEventListener('pointerup',loslassen,true);
  window.addEventListener('pointercancel',loslassen,true);
  // window loses focus (alt-tab, on-screen keyboard): even then
  // no ghost may stay behind.
  window.addEventListener('blur',geistWeg);
}
// A click on a FILLED gap returns the word to the box (otherwise
// a wrongly placed word could not be corrected).
function wbZurueck(luecke){
  if(!wb) return false;
  const wort=(luecke.textContent||'').trim();
  if(!wort) return false;
  luecke.textContent=''; luecke.classList.remove('hat-wort');
  const kasten=wb.querySelector('.wb-inhalt');
  if(kasten && wb.hidden===false){
    const s=document.createElement('span');
    s.className='wb-wort'; s.textContent=wort; s.dataset.wort=wort;
    kasten.appendChild(s);
  }
  return true;
}

// A click hits the innermost element (polygon, image, text). But what moves is
// the top-level object -- e.g. Group > UpArrow > polygon.
function topObj(el, svg){
  let g = (el.closest && el.closest('g.obj')) || null;
  while(g && g.parentNode !== svg){
    const p = g.parentNode;
    g = (p && p.closest && p.closest('g.obj')) || null;
  }
  return g;
}

// Does this object have a CLICK behaviour? (effect, profile colour, layer game,
// Audio, ShowHide, Vibration, page link.)
function wirkung(g){
  // The dice cup carries `data-wuerfel` on the INNER <g> (the object
  // frame is only created in the converter) -- so look there too.
  return !!(g && (g.dataset.effect || g.dataset.farben || g.dataset.schaltet
    || g.dataset.audio || g.dataset.paudio || g.dataset.showhide
    || g.dataset.showhideAuf || g.dataset.goto || g.dataset.nav
    || g.dataset.doc || g.dataset.ext || g.dataset.bewegung
    || (g.querySelector && g.querySelector('g[data-wuerfel]'))
    || (g.dataset.vib === '1' && g.dataset.vibk === '1')));
}
// "bring forward" on touch -- but only WITHIN its own
// Z level. The level is the position in the XML order (data-z); the
// format stores no number of its own. The limit is the next LOCKED
// object that lies behind the touched one in the XML: beyond that it may not go.
// Evidence (`a sample page`): the non-quadrilaterals lie
// BEHIND the cage, the quadrilaterals in front -- whoever appends everything
// to the SVG end puts ALL shapes in front of the cage and destroys the
// task. The end station is <g class="oben"> (layer game): behind it lie
// handwriting and tools that always stay on top.
function nachVorn(g, svg){
  if(!g || !svg) return;
  const z = parseInt(g.dataset.z, 10);
  const ende = svg.querySelector(':scope > g.oben');
  if(!isFinite(z)){ svg.insertBefore(g, ende); return; }
  let grenze = null;
  svg.querySelectorAll(':scope > g.obj').forEach(o=>{
    if(grenze || o === g || o.dataset.lock !== 'Lock') return;
    const oz = parseInt(o.dataset.z, 10);
    if(!isFinite(oz) || oz <= z) return;
    // only limits WITHIN the object level: tool icons stand behind
    // <g class="oben"> (handwriting) -- nothing may be sorted above them,
    // otherwise the object suddenly lies above the handwriting.
    if(ende && !(o.compareDocumentPosition(ende) & Node.DOCUMENT_POSITION_FOLLOWING)) return;
    grenze = o;
  });
  // remember the original slot so "reset" restores the stacking
  if(!g._zAnker) g._zAnker = {el: g.nextElementSibling, parent: g.parentNode};
  svg.insertBefore(g, grenze || ende);
}

// click target = the INNERMOST object with its own behaviour: in `a sample file`
// the audio widget lies IN a group (page 4) -- topObj() returned the group,
// which carries no data-audio (measured: play() 0x). Without a hit it stays
// with the topmost object as before.
function klickObjekt(evt, oben){
  let n = (evt.target.closest && evt.target.closest('g.obj')) || null;
  let treffer = null;
  while(n){
    if(wirkung(n)) treffer = n;
    if(n === oben) break;
    n = (n.parentNode && n.parentNode.closest
         && n.parentNode.closest('g.obj')) || null;
  }
  return treffer || oben;
}

// click effect from the XML (InvertColourEffect). Fired on release without
// movement -- not via the click event: preventDefault on
// pointerdown and setPointerCapture suppress or falsify "click".
// ---------------------------------------------------------- Schichtspiel
// <ObjectOrder Target="…"> on a text: click brings the associated
// structure layer forward (over the number board) or sends it back.
function toggleLayer(svg, ziel, willAn, order){
  const g = svg.querySelector('g.obj[data-oid="' + ziel + '"]');
  const oben = svg.querySelector('g.oben');
  if(!g || !oben) return;
  if(!g._anker) g._anker = {parent: g.parentNode, next: g.nextSibling};
  if(order === 'bottom'){
    // Order="Bottom" = backwards. If the object was brought forward by "Forward",
    // this is the way back to the old slot (layer games in `100er-Tafel` and
    // `a sample file`). Otherwise it means "behind all objects" -- in
    // `a sample file` a click on Mariam's belly lifts the scene.
    if(g.parentNode === oben && g._anker && g._anker.parent){
      g._anker.parent.insertBefore(g, g._anker.next);
    } else {
      // all the way back. If the object is already the rearmost, it stays there --
      // a second click must NOT bring it forward again.
      const erstes = svg.querySelector(':scope > g.obj');
      if(erstes && erstes !== g) svg.insertBefore(g, erstes);
    }
  } else if(willAn){
    oben.appendChild(g);
  } else if(g._anker && g._anker.parent){
    g._anker.parent.insertBefore(g, g._anker.next);
  }
  // No text content is changed -- the labels are part of the file.
}

// ---------------------------------------------------------------- Audio
// <Audio> of the file: the MP3 is base64 in THIS file (one <audio> per
// source, widget refers via id). When it plays is told by the XML:
//   click on the widget   -> play / pause (the widget is the GUI of the
//                            Formats: Play-Kreis + Fortschrittsbalken)
//   AutoPlay="true"       -> on opening the page
//   Loop="true"           -> repeat
//   <PlayAudio URL=...>   -> click on THIS object plays the file
function audioEl(g){ return g && g.dataset.audio
  ? document.getElementById(g.dataset.audio) : null; }
function audioNub(g){
  const el = audioEl(g); if(!el) return;
  const nub = g.querySelector('.aw-nub'), track = g.querySelector('.aw-track');
  if(!nub || !track) return;
  const tx = +track.getAttribute('x'), tw = +track.getAttribute('width');
  const nw = +nub.getAttribute('width');
  const d = (el.duration && isFinite(el.duration))
    ? Math.min(1, Math.max(0, el.currentTime / el.duration)) : 0;
  nub.setAttribute('transform',
    'translate(' + (tx + d * Math.max(0, tw - nw)).toFixed(2) + ',0)');
}
// share (0…1) of the spot under the finger on the bar. Via the
// screen matrix of the bar -- independent of page zoom and object position.
function audioAnteil(bar, evt){
  const m = bar.getScreenCTM && bar.getScreenCTM();
  if(!m) return 0;
  const p = bar.ownerSVGElement.createSVGPoint();
  p.x = evt.clientX; p.y = evt.clientY;
  const q = p.matrixTransform(m.inverse());
  // The bar does NOT start at 0 but at its x position in the widget
  // (measured: the middle of the bar gave 68 instead of 53 -> share 64 % instead of 50 %).
  const x0 = +bar.getAttribute('x') || 0;
  const w = +bar.getAttribute('width') || 1;
  return Math.min(1, Math.max(0, (q.x - x0) / w));
}
function audioSeek(g, evt){
  const el = audioEl(g); if(!el) return;
  const bar = g.querySelector('.aw-track'); if(!bar) return;
  if(!(el.duration && isFinite(el.duration))) return;
  try{ el.currentTime = audioAnteil(bar, evt) * el.duration; }catch(e){}
  audioNub(g);
}
function audioStoppen(svg){
  if(!svg) return;
  svg.querySelectorAll('g.obj[data-audio]').forEach(g=>{
    const el = audioEl(g); if(el && !el.paused) el.pause();
  });
}
// sequence as in the original: 1st click = from the start
// play, 2nd click = PAUSE, 3rd click = CONTINUE at that spot. Only when
// the file has run to the end does the next click start from the beginning.
function audioToggle(g){
  const el = audioEl(g); if(!el) return;
  if(!el.paused){ el.pause(); return; }
  const amEnde = el.ended
    || (el.duration && isFinite(el.duration)
        && el.currentTime >= el.duration - 0.01);
  if(amEnde){ try{ el.currentTime = 0; }catch(e){} audioNub(g); }
  const p = el.play(); if(p && p.catch) p.catch(()=>{});
}
// PlayAudio: reference OUTSIDE the file (e.g. the teacher CD of the a sample file
// materials). The path is taken over as if it were present; if the
// file is missing on the machine, the click has no effect (not a converter error).
function dateiAudio(g){
  if(!g._pa){
    g._pa = new Audio(g.dataset.paudio);
    g._pa.addEventListener('error', ()=>{});        // toter Pfad: still
  }
  try{ g._pa.currentTime = 0; }catch(e){}
  const p = g._pa.play(); if(p && p.catch) p.catch(()=>{});
}

// <Document>: click opens the file shipped inside the .etng (PDF worksheet).
// The bytes sit base64 in a <script type="text/plain">; from that a
// blob URL is built -- a data: reference would be blocked by Chrome as a top-level
// navigation. If the popup blocker interferes, it is downloaded.
function oeffneDokument(g){
  const q = document.getElementById(g.dataset.doc || '');
  if(!q) return;
  let bin;
  try{ bin = atob((q.textContent || '').replace(/[^A-Za-z0-9+/=]/g, '')); }
  catch(e){ return; }
  const arr = new Uint8Array(bin.length);
  for(let i = 0; i < bin.length; i++) arr[i] = bin.charCodeAt(i);
  let url = '';
  try{ url = URL.createObjectURL(new Blob([arr],
        {type: q.dataset.mime || 'application/pdf'})); }catch(e){ return; }
  g._dokUrl = url;
  const w = window.open(url, '_blank');
  if(!w){
    const a = document.createElement('a');
    a.href = url; a.download = q.dataset.name || 'dokument';
    document.body.appendChild(a); a.click(); a.remove();
  }
}

// <ShowHide>: click hides, the next click brings it back. Empty
// target = the object itself (convention as with EnableDisableEffect).
function showToggle(g, svg){
  const ziel = g.dataset.showhideAuf;
  const t = ziel ? ((svg && svg.querySelector('g.obj[data-oid="' + ziel + '"]')) || g)
                 : g;
  t.classList.toggle('versteckt');
}

// Brightness/Contrast as a SWITCH (EnableDisableEffect): the card carries the
// filter <filter id=bcN> in the SVG; it is switched via inline style because that
// reliably overrides the presentation attribute -- otherwise the class
// .invertiert would interfere (previous misbehaviour: the click did not
// up but inverted the colours). Toggle.
function bcSetzen(g, an){
  if(!g || !g.dataset.bc) return;
  g.style.filter = an ? g.dataset.bc : 'none';
}
function bcToggle(g){
  const an = !!g.style.filter && g.style.filter.indexOf('url(') >= 0;
  bcSetzen(g, !an);
}

// toggle effect: invert or -- via profile -- next colour of the list.
function toggleEffect(el){
  if(!el) return;
  // PIXEL effect: the effect is baked into the image and cannot
  // not switch off via CSS. For switch targets the UNFILTERED
  // image is therefore embedded too (data-pxaus) -- the click swaps the href.
  // Before, the code fell back to .invertiert: the click then "switched"
  // a colour inversion (wrong-looking effect).
  const px = el.querySelector('image[data-pxaus]');
  if(px){
    const an = px.getAttribute('href');
    const aus = px.dataset.pxaus;
    px.setAttribute('href', an === aus ? px.dataset.pxan : aus);
    if(!px.dataset.pxan) px.dataset.pxan = an;
    return;
  }
  if(el.dataset.bc){ bcToggle(el); return; }
  if(el.dataset.farben){
    const liste = el.dataset.farben.split(';');
    const i = (parseInt(el.dataset.farbindex || '0', 10) + 1) % liste.length;
    el.dataset.farbindex = i;
    el.style.color = liste[i];
  } else {
    el.classList.toggle('invertiert');
  }
}

// BounceAnimation / RotateAnimation: run ONCE on click
// (`AnimateOnClick="true"`, `RepeatBehavior Mode="Numbered" Iteration="1"`).
// The duration comes from <AnimationConfiguration AnimationTime="…">.
// The jump height is NOT in the file -- 18 % of the object height is set.
function startAnim(g){
  const art = g.dataset.bewegung;
  const ms = g.dataset.bewegMs || '3000';
  g.style.setProperty('--anim-ms', ms + 'ms');
  g.classList.remove('bewegt-huepfen', 'bewegt-drehen');
  void g.getBoundingClientRect();          // Neustart erzwingen
  g.classList.add(art === 'rotate' ? 'bewegt-drehen' : 'bewegt-huepfen');
  g.addEventListener('animationend', function weg(){
    g.classList.remove('bewegt-huepfen', 'bewegt-drehen');
    g.removeEventListener('animationend', weg);
  });
}

// vibration (VibrateAnimation) -- measured against an Easiteach video,
// 30 s at 60 fps:
//   ContinuousVibration=true OR RepeatBehavior Forever -> vibrate continuously
//   Pulse=N -> one pulse every N SECONDS (cross 1.000 s, flash 10.000 s)
//   AnimateOnClick=false -> start on page load
//   AnimationTime -> ms per direction, AutoReverse => cycle twice
function startVib(g){
  if(!g || g.dataset.vib !== '1') return;
  const zeit = Math.max(10, parseFloat(g.dataset.vibt || '100'));
  const zyklus = (2 * zeit) / 1000;                 // AutoReverse: hin + zurueck
  const dauerMs = Math.max(50, (parseFloat(String(
      g.style.getPropertyValue('--vib-dauer')).replace('s','')) || 0.75) * 1000);
  const lauf = (anzahl)=>{
    g.style.animation = 'none';
    void g.getBoundingClientRect();                 // Reflow: Neustart erzwingen
    g.style.animation = 'wackeln ' + zyklus + 's ease-in-out ' + anzahl;
  };
  if(g.dataset.vibc === '1'){ lauf('infinite'); return; }   // continuous vibration
  const periode = Math.max((parseFloat(g.dataset.vibp || '1') || 1) * 1000,
                           dauerMs);                // Grenzfall: Dauer > Periode
  lauf(dauerMs + 'ms');                            // 1. Impuls sofort
  if(!g._vibTakt){
    g._vibTakt = setInterval(()=>lauf(dauerMs + 'ms'), periode);
  }
}

function applyEffect(g, svg){
  if(!g) return;
  // dice cup: the click on the cup is the throw.
  if(g.dataset.wuerfel){ diWurf(g); return; }
  const diIn = g.querySelector && g.querySelector('g[data-wuerfel]');
  if(diIn){ diWurf(diIn); return; }
  // audio first: the widget is a play button, not a switch.
  if(g.dataset.audio){ audioToggle(g); return; }
  if(g.dataset.showhide || g.dataset.showhideAuf){ showToggle(g, svg); return; }
  if(g.dataset.paudio){ dateiAudio(g); return; }
  if(g.dataset.vib === '1' && g.dataset.vibk === '1') startVib(g);  // auf Klick
  if(g.dataset.bewegung){ startAnim(g); return; }
  if(g.dataset.goto){
    // <Link Type="Internal"> : show the named page (navigation like the
    // bar, so that mark/arrow keys share the same state).
    const ziel = [...document.querySelectorAll('.page')]
                   .findIndex(p => p.dataset.pid === g.dataset.goto);
    if(ziel >= 0) show(ziel);
    return;
  }
  if(g.dataset.nav){
    // <NextPrevious IsNext>: "next"/"back" sign of the file. It starts
    // from the page the sign lies on -- in paging mode that is
    // the open page, in the overview the right one anyway.
    const p = g.closest ? g.closest('.page') : null;
    let i = p ? pages.indexOf(p) : idx;
    if(i < 0) i = idx;
    show(i + (g.dataset.nav === 'prev' ? -1 : 1));
    return;
  }
  if(g.dataset.doc){ oeffneDokument(g); return; }
  if(g.dataset.ext){
    // external web link: new tab, no referrer (noopener).
    window.open(g.dataset.ext, '_blank', 'noopener');
    return;
  }
  if(g.dataset.schaltet){
    // left = switch on, right = switch off (derived from the layout).
    toggleLayer(svg, g.dataset.schaltet, g.dataset.schaltetArt !== 'aus',
                g.dataset.order || 'forward');
    return;
  }
  // special adjustment from the profile: any colour sequence on click
  // (e.g. hook-and-loop tiles blue <-> red). Takes precedence over inverting.
  // effect switch: the target may be another object (switch -> lamp)
  const ziel = g.dataset.effektAuf;
  if(ziel){
    const t = (svg && svg.querySelector('g.obj[data-oid="' + ziel + '"]')) || g;
    toggleEffect(t);
  }
}

document.querySelectorAll('[data-vib]').forEach(g=>{
  if(g.dataset.vibk !== '1') startVib(g);          // AnimateOnClick=false: beim Laden
});

// <FollowPathAnimation>: AnimateOnClick=false runs by itself (SMIL in the SVG,
// begin="0s"); if it says begin="indefinite", the movement is
// started on click (beginElement) -- the same reading as for vibration.
document.querySelectorAll('animateMotion[data-bahn][begin="indefinite"]')
  .forEach(a=>{
    const g = a.closest('g.obj');
    if(g) g.addEventListener('click', ()=>{ try{ a.beginElement(); }catch(e){} });
  });

// switchable Brightness/Contrast: start state from IsDefaultStartState. The
// inline style is the truth for "on/off" -- the filter attribute only covers
// the first render (without JS).
document.querySelectorAll('g.obj[data-bc]').forEach(g=>
  bcSetzen(g, g.dataset.bcstart === '1'));

// audio widget: progress bar follows the play position
// (timeupdate fires ~4x/s -- more precise than any own tick).
document.querySelectorAll('g.obj[data-audio]').forEach(g=>{
  const el = audioEl(g); if(!el) return;
  el.addEventListener('timeupdate', ()=>audioNub(g));
  el.addEventListener('ended', ()=>audioNub(g));
  el.addEventListener('loadedmetadata', ()=>audioNub(g));
  audioNub(g);
});

document.querySelectorAll('.page svg').forEach(svg=>{
  svg.querySelectorAll(':scope > g.obj').forEach(g=>{
    g.dataset.t0 = g.getAttribute('transform');
    const l = g.dataset.lock;
    g.style.cursor = (l==='Lock') ? 'default' : (l==='Clone' ? 'copy'
      : (l==='AllowRotation' ? (TRF ? 'default' : 'grab') : 'grab'));
  });
  // EVERY page with a drawing tool needs the handle layer -- otherwise
  // passtGriffe() returns 'voll' but there is no layer the handles
  // could be drawn (the set square could
  // cannot rotate).
  if(TRF || svg.querySelector('g.obj[data-werkzeug]')){
    const eb = document.createElementNS('http://www.w3.org/2000/svg','g');
    eb.setAttribute('class','griffe');
    svg.appendChild(eb);                        // letzte Ebene = liegt darueber
  }

  // Distometer: the value is in the unit of the PAGE and is computed from the
  // arc length of the line. If a value is changed, the
  // page scale is reset -- all other measuring lines of the page
  // proportionally.
  // CreateText: a click creates a text field that can be typed into
  // immediately (foreignObject with contenteditable). It is an object like any
  // other -- movable, and "reset" removes it.
  function textNeu(svg, p){
    const NS = 'http://www.w3.org/2000/svg';
    const XH = 'http://www.w3.org/1999/xhtml';
    const g = document.createElementNS(NS, 'g');
    g.setAttribute('class', 'obj');
    g.dataset.lock = 'None';
    g.dataset.neu = 'text';
    g.dataset.x = p.x; g.dataset.y = p.y;
    g.dataset.w = 220; g.dataset.h = 56;
    g.setAttribute('transform',
      `translate(${p.x.toFixed(3)},${p.y.toFixed(3)})`);
    const fo = document.createElementNS(NS, 'foreignObject');
    fo.setAttribute('x','0'); fo.setAttribute('y','0');
    fo.setAttribute('width','220'); fo.setAttribute('height','56');
    const d = document.createElementNS(XH, 'div');
    d.setAttribute('class', 'neutext');
    d.setAttribute('contenteditable', 'true');
    fo.appendChild(d);
    g.appendChild(fo);
    svg.appendChild(g);
    try{ d.focus(); }catch(e){}
    return g;
  }

  // ClozeMode: a click on a word turns it into a GAP, the word moves
  // into the word bank. A click on the gap brings it back. The assignment
  // is nowhere in the format -- the word is read from the text on click.
  function wortbankBox(){
    let b = document.getElementById('wortbank');
    if(b) return b;
    b = document.createElement('div');
    b.id = 'wortbank'; b.className = 'wb';
    const kopf = document.createElement('div');
    kopf.className = 'wb-kopf';
    const tit = document.createElement('span');
    tit.textContent = 'Wortbank';
    const zu = document.createElement('button');
    zu.className = 'wb-zu'; zu.type = 'button';
    zu.setAttribute('aria-label', 'schliessen');
    zu.textContent = '\u00d7';
    kopf.appendChild(tit); kopf.appendChild(zu);
    const inhalt = document.createElement('div');
    inhalt.className = 'wb-inhalt';
    b.appendChild(kopf); b.appendChild(inhalt);
    document.body.appendChild(b);
    return b;
  }
  const CLOZE_TRENNER = " .,;:!?'()[]<>/-\t";
  function clozeIstWort(c){ return CLOZE_TRENNER.indexOf(c) < 0; }
  function wortUnter(evt){
    let r = null;
    if(document.caretRangeFromPoint){
      r = document.caretRangeFromPoint(evt.clientX, evt.clientY);
    } else if(document.caretPositionFromPoint){
      const p = document.caretPositionFromPoint(evt.clientX, evt.clientY);
      if(p){ r = document.createRange(); r.setStart(p.offsetNode, p.offset); }
    }
    if(r && r.startContainer && r.startContainer.nodeType === 3){
      const t = r.startContainer, txt = t.nodeValue || '';
      let a = r.startOffset, b = a;
      while(a > 0 && clozeIstWort(txt.charAt(a-1))) a--;
      while(b < txt.length && clozeIstWort(txt.charAt(b))) b++;
      if(b > a) return {knoten: t, von: a, bis: b, wort: txt.slice(a, b)};
    }
    // Clicked beside it (e.g. in the empty part of the text box): take the NEXT
    // word in the hit text object (up to 60 px away). The click hit the white
    // box, not the letter.

    const box = evt.target.closest && evt.target.closest('.neutext, foreignObject, g.obj');
    if(!box) return null;
    const lauf = document.createTreeWalker(box, NodeFilter.SHOW_TEXT);
    let best = null, bestD = 61, n;
    while((n = lauf.nextNode())){
      const txt = n.nodeValue || '';
      let i = 0;
      while(i < txt.length){
        if(!clozeIstWort(txt.charAt(i))){ i++; continue; }
        const a = i;
        while(i < txt.length && clozeIstWort(txt.charAt(i))) i++;
        const rg = document.createRange();
        rg.setStart(n, a); rg.setEnd(n, i);
        const rr = rg.getBoundingClientRect();
        const dx = Math.max(rr.left - evt.clientX, 0, evt.clientX - rr.right);
        const dy = Math.max(rr.top - evt.clientY, 0, evt.clientY - rr.bottom);
        const d = Math.hypot(dx, dy);
        if(d < bestD){ bestD = d; best = {knoten: n, von: a, bis: i, wort: txt.slice(a, i)}; }
      }
    }
    return best;
  }
  function clozeMachen(evt){
    const w = wortUnter(evt);
    if(!w) return false;
    const r = document.createRange();
    r.setStart(w.knoten, w.von); r.setEnd(w.knoten, w.bis);
    const breite = Math.max(24, r.getBoundingClientRect().width);
    const sp = document.createElement('span');
    sp.className = 'luecke';
    sp.dataset.wort = w.wort;
    sp.style.width = breite.toFixed(1) + 'px';
    r.deleteContents();
    r.insertNode(sp);
    const box = wortbankBox();
    const karte = document.createElement('span');
    karte.className = 'wb-wort';
    karte.dataset.neu = '1';
    karte.textContent = w.wort;
    box.querySelector('.wb-inhalt').appendChild(karte);
    box.hidden = false;
    return true;
  }
  function clozeZurueck(sp){
    const wort = sp.dataset.wort || '';
    if(sp.parentNode) sp.parentNode.replaceChild(document.createTextNode(wort), sp);
    const box = document.getElementById('wortbank');
    if(box){
      const karte = [].slice.call(box.querySelectorAll('.wb-wort[data-neu]'))
        .filter(e=>e.textContent === wort)[0];
      if(karte) karte.remove();
    }
  }

  // WortWallet (one sample) = show and hide the word bank of the page. It is
  // NO mouse tool: the mode stays where it is.
  function wortbankUmschalten(){
    const b = document.getElementById('wortbank');
    if(!b) return;                       // page without a word bank: nothing to do
    b.hidden = !b.hidden;
  }

  // measured value as text: integer when integer, otherwise up to two
  // decimals with a comma (two lines of different length both showed
  // "1 px").
  function zahlText(x){
    const r = Math.round(x * 100) / 100;
    if(Math.abs(r - Math.round(r)) < 0.005) return String(Math.round(r));
    return r.toFixed(2).replace(/0+$/, '').replace(/[.]$/, '').replace('.', ',');
  }
  // ---------------------------------------------------------- Zirkel
  // A drag the tip = draw an arc (the compass swings about the needle),
  // B drag the body = move (done by the normal object drag),
  // C drag the needle = change the radius (the needle stays).
  // Everything in presentation mode, without choosing a tool.
  const zkZug = new WeakMap();
  function zkMitte(g){
    const w = +g.dataset.w, h = +g.dataset.h;
    return {x: (+g.dataset.x) + w / 2, y: (+g.dataset.y) + h / 2};
  }
  // arc in pieces of at most 90 degrees. A SINGLE A command flips
  // above 180 degrees and was gone from 360 -- then the already
  // drawn circle as soon as one pulled a bit too far:
  // drawn is drawn. The angle is counted along for that and at
  // clamped to 360 degrees instead of re-reading it from the hand position.
  function zkBogen(pfad, m, r, a0, d){
    const rad = Math.PI / 180;
    const n = Math.max(1, Math.ceil(Math.abs(d) / 90));
    let out = 'M' + (m.x + r * Math.cos(a0 * rad)).toFixed(2) + ','
                  + (m.y + r * Math.sin(a0 * rad)).toFixed(2);
    for(let i = 1; i <= n; i++){
      const a = a0 + d * i / n;
      out += ' A' + r.toFixed(2) + ',' + r.toFixed(2) + ' 0 0 '
           + (d > 0 ? 1 : 0) + ' ' + (m.x + r * Math.cos(a * rad)).toFixed(2)
           + ',' + (m.y + r * Math.sin(a * rad)).toFixed(2);
    }
    pfad.setAttribute('d', out);
    // record the points, otherwise the eraser does not find the arc
    // (`eraseAt` works via `path._punkte`; a pure A command has
    // none -- then the circle cannot be erased).
    const npts = Math.max(8, Math.ceil(Math.abs(d) / 5));
    pfad._punkte = [];
    for(let i = 0; i <= npts; i++){
      const a = a0 + d * i / npts;
      pfad._punkte.push([m.x + r * Math.cos(a * rad),
                         m.y + r * Math.sin(a * rad)]);
    }
  }
  // ----------------------------------------------------- Schieblehre
  // pull the jaws on both sides, click the measured value. The value is the clear
  // width between the jaws: (RightOffset - LeftOffset) - 108, times factor.
  const jawZug = new WeakMap();
  const armZug = new WeakMap();
  // Is an eraser stroke running? Only then does pointermove erase (before,
  // merely passing over a spot erased -- the eraser worked like
  // a sponge without a button).
  const radierZug = new WeakMap();
  // degree value from the hand position: 0 degrees = arm to the left, 90 = up.
  // half circle: 0..180 (below the baseline there is nothing to measure),
  // Vollkreis: 0..360.
  function mmWinkel(g, p){
    const t = wzLokal(g, p);
    const cx = +g.dataset.mmCx, cy = +g.dataset.mmCy;
    const dx = t.x - cx, dy = cy - t.y;
    // direction as printed (photos): BOTH devices
    // have the 0 on the left and count clockwise (90 top, 180 right,
    // 270 bottom). The half circle ends at 180.
    let w = 180 - Math.atan2(dy, dx) * 180 / Math.PI;
    w = (w % 360 + 360) % 360;
    if(g.dataset.mmVoll !== '1' && w > 180) w = (w > 270) ? 0 : 180;
    return w;
  }
  // angle wedge: sector from the 0 mark to the measuring arm, ALWAYS in the direction of the
  // printed scale (never flipping over, even beyond 180 degrees).
  // On the photo the 0 sits on the left and the arm 37 degrees off --
  // exactly this piece is filled.
  // wedge angle: 0 mark half circle left (180), full circle right (0);
  // arm: half circle 180 - w, full circle w.
  function mmKeil(g, w){
    const pf = g.querySelector('.mm-keil'); if(!pf) return;
    const cx = +g.dataset.mmCx, cy = +g.dataset.mmCy;
    const r = (+g.dataset.mmR || 100) * 0.97;
    const a0 = 180;                              // viewing angle of the 0 mark: on the left
    // The ASCENDING range from 0 to the hand is spanned -- i.e.
    // in the direction of the scale (0 -> 10 -> ... -> w), even if that goes beyond 180
    // degrees. Photo: hand at 330, marked is the whole
    // arc 0...330 in blue; NOT marked stays the rest 330...360
    // ("smaller 0"). This remainder must NOT be coloured -- wrong.
    const d = -w;
    if(Math.abs(d) < 0.2 || Math.abs(d) > 359.8){ pf.setAttribute('d', ''); return; }
    const rad = Math.PI / 180;
    const pt = a => [(cx + r * Math.cos(a*rad)).toFixed(2),
                     (cy - r * Math.sin(a*rad)).toFixed(2)];
    const p0 = pt(a0), p1 = pt(a0 + d);
    // SVG arc: (large-arc, sweep). Our angle a grows counter-
    // clockwise (y is mirrored) -> sweep 0 for positive d, 1 for
    // negative. AND: beyond 180 degrees large-arc=1 must be set,
    // otherwise the browser takes the small arc and marks the rest
    // ("smaller 0") instead of the ascending range.
    // ATTENTION: an SVG arc has SEVEN values -- rx ry x-axis-rotation
    // large-arc sweep x y. Without the rotation the path is invalid and is
    // NOT drawn at all.
    const gross = Math.abs(d) > 180 ? 1 : 0;
    pf.setAttribute('d', 'M' + cx.toFixed(2) + ',' + cy.toFixed(2) +
        ' L' + p0[0] + ',' + p0[1] +
        ' A' + r.toFixed(2) + ',' + r.toFixed(2) + ' 0 ' + gross + ' ' +
        (d > 0 ? 0 : 1) + ' ' + p1[0] + ',' + p1[1] + ' Z');
  }
  function mmSetzen(g, w, kum){
    const cx = +g.dataset.mmCx, cy = +g.dataset.mmCy;
    const voll = g.dataset.mmVoll === '1';
    // rotation direction: SVG rotates positively CLOCKWISE; the arm is drawn
    // to the LEFT (0 of the scale), so it turns by w clockwise onto
    // the spot with the scale value w. Both devices compute alike (the 0
    // is on the left for both, printed clockwise).
    const dreh = w;
    // display = scale value at which the arm tip stands (photo: arm at
    // 330 -> bubble 330). No summing up any more -- the device measures the position,
    // not the path (the display showed the wrong value).
    const roh = w;
    const anzeige = voll ? ((roh % 360) + 360) % 360 : roh;
    g.dataset.mmW = anzeige.toFixed(1);
    const arm = g.querySelector('.mm-arm');
    if(arm) arm.setAttribute('transform',
              'rotate(' + dreh.toFixed(2) + ',' + cx + ',' + cy + ')');
    mmKeil(g, w);
    const t = g.querySelector('[data-mm-wert]');
    if(t) t.textContent = Math.round(anzeige) + '\u00b0';
  }
  function cpZahl(v){
    const r = Math.round(v * 100) / 100;
    if(Math.abs(r - Math.round(r)) < 0.005) return String(Math.round(r));
    return r.toFixed(2).replace(/0+$/, '').replace(/[.]$/, '').replace('.', ',');
  }
  function cpWert(g){
    const f = parseFloat(g.dataset.cpF) || 1;
    const e = g.dataset.cpEinheit || 'mm';
    const v = (+g.dataset.cpRo - +g.dataset.cpLo - 108) * f;
    return cpZahl(v) + (e ? ' ' + e : '');
  }
  function cpWertSetzen(g){
    const t = g.querySelector('.cp-wert');
    if(t) t.textContent = cpWert(g);
  }
  function cpBearbeiten(lab){
    const g = lab.closest('g.obj'); if(!g) return;
    const f = parseFloat(g.dataset.cpF) || 1;
    const e = g.dataset.cpEinheit || 'mm';
    const roh = +g.dataset.cpRo - +g.dataset.cpLo - 108;
    if(!isFinite(roh)) return;
    const eingabe = prompt('Measured value (number and unit, e.g. 20 mm):',
                           cpZahl(roh * f) + ' ' + e);
    if(eingabe === null) return;
    const mm = String(eingabe).trim().match(/^([0-9]+(?:[.,][0-9]+)?)[ ]*(.*)$/);
    if(!mm) return;
    const wert = parseFloat(mm[1].replace(',', '.'));
    if(!isFinite(wert) || wert < 0) return;
    g.dataset.cpEinheit = (mm[2] || '').trim() || e;
    g.dataset.cpF = (roh > 0.001 ? wert / roh : 1);   // calibration of the jaws
    cpWertSetzen(g);
    const sv = g.ownerSVGElement; if(sv && typeof merk === 'function') merk(sv);
  }
  function distBearbeiten(lab){
    const seite = lab.closest('.page'), g = lab.closest('g.obj');
    if(!seite || !g) return;
    const einheit = seite.dataset.einheit || 'px';
    const faktor = parseFloat(seite.dataset.faktor) || 1;
    const len = parseFloat(g.dataset.distlen);
    if(!isFinite(len) || len <= 0) return;
    const alt = zahlText(len * faktor);
    // The box is the ONLY place where a unit can be set
    // typing "5 km" sets value AND unit of the whole page,
    // "5" alone only the value (the existing unit stays).
    const eingabe = prompt('Length (number and unit, e.g. 5 km):',
                           alt + ' ' + einheit);
    if(eingabe === null) return;
    const mm = String(eingabe).trim().match(/^([0-9]+(?:[.,][0-9]+)?)[ ]*(.*)$/);
    if(!mm) return;
    const wert = parseFloat(mm[1].replace(',', '.'));
    if(!isFinite(wert) || wert <= 0) return;
    const neuE = (mm[2] || '').trim() || einheit;
    const f2 = wert / len;
    seite.dataset.faktor = f2;
    seite.dataset.einheit = neuE;
    seite.querySelectorAll('g.obj[data-distlen]').forEach(o2=>{
      const L = parseFloat(o2.dataset.distlen);
      const t = o2.querySelector('.distlabel text');
      if(!t || !isFinite(L)) return;
      t.textContent = zahlText(L * f2) + ' ' + neuE;
      const r = o2.querySelector('.distlabel rect');
      if(r && t.getBBox){
        const b = t.getBBox();
        r.setAttribute('x', (b.x - 7).toFixed(2));
        r.setAttribute('width', (b.width + 14).toFixed(2));
      }
    });
  }

  // erasing the Distometer: click NEAR ONE END
  // shortens the line to the click spot, a click in the MIDDLE deletes it.
  function distNeu(g, pts){
    const pl = g.querySelector('polyline'); if(!pl || pts.length < 2) return;
    pl.setAttribute('points', pts.map(p=>p[0].toFixed(2)+','+p[1].toFixed(2)).join(' '));
    let L = 0;
    for(let i=0;i<pts.length-1;i++) L += Math.hypot(pts[i+1][0]-pts[i][0], pts[i+1][1]-pts[i][1]);
    g.dataset.distlen = L;
    const seite = g.closest('.page');
    const f = parseFloat(seite && seite.dataset.faktor) || 1;
    // Without a unit in the file the unit is px:
    // the box ALWAYS sits on the line.
    const u = (seite && seite.dataset.einheit) || 'px';
    const NS = 'http://www.w3.org/2000/svg';
    let lab = g.querySelector('.distlabel');
    if(!lab){
            // newly drawn measuring line: create the box (white, grey border)
      lab = document.createElementNS(NS, 'g');
      lab.setAttribute('class', 'distlabel');
      const rr = document.createElementNS(NS, 'rect');
      rr.setAttribute('fill', '#ffffff');
      rr.setAttribute('stroke', '#9a9a9a');
      rr.setAttribute('stroke-width', '1');
      const tt = document.createElementNS(NS, 'text');
      tt.setAttribute('text-anchor', 'middle');
      tt.setAttribute('dominant-baseline', 'central');
      tt.setAttribute('font-family', 'Arial,Helvetica,sans-serif');
      tt.setAttribute('font-size', '18');
      tt.setAttribute('fill', '#000000');
      lab.appendChild(rr); lab.appendChild(tt); g.appendChild(lab);
    }
    const t = lab.querySelector('text'), r = lab.querySelector('rect');
    let h = L/2, acc = 0, mx = pts[pts.length-1][0], my = pts[pts.length-1][1];
    for(let i=0;i<pts.length-1;i++){
      const a = pts[i], b = pts[i+1], seg = Math.hypot(b[0]-a[0], b[1]-a[1]);
      if(seg <= 0) continue;
      if(acc + seg >= h){ const k = (h-acc)/seg;
        mx = a[0] + (b[0]-a[0])*k; my = a[1] + (b[1]-a[1])*k; break; }
      acc += seg;
    }
    if(t) t.textContent = zahlText(L*f) + ' ' + u;
    const bh = 28, bw = 0.58*18*String(t ? t.textContent : '').length + 14;
    if(r){ r.setAttribute('x', (mx-bw/2).toFixed(2));
           r.setAttribute('y', (my-bh/2-6).toFixed(2));
           r.setAttribute('width', bw.toFixed(2));
           // WITHOUT height only the border stroke of the box remains --
           // the number appeared unframed.
           r.setAttribute('height', bh.toFixed(2)); }
    if(t){ t.setAttribute('x', mx.toFixed(2)); t.setAttribute('y', (my-6).toFixed(2)); }
  }

  // connecting lines (rubber band): if one end of a line hangs on an object,
  // it is dragged along when moving. Anchor point = share of the target box.
  function linkFolgen(svg, g){
    const id = g.dataset.oid; if(!id) return;
    const gx = parseFloat(g.dataset.x)||0, gy = parseFloat(g.dataset.y)||0;
    let bb; try{ bb = g.getBBox(); }catch(e){ return; }
    svg.querySelectorAll('g.obj[data-link-a],g.obj[data-link-b]').forEach(ln=>{
      const pl = ln.querySelector('polyline'); if(!pl) return;
      const pts = (pl.getAttribute('points')||'').trim().split(/\\s+/)
          .map(v=>v.split(',').map(Number)).filter(q=>q.length===2 && isFinite(q[0]));
      if(pts.length < 2) return;
      const lx = parseFloat(ln.dataset.x)||0, ly = parseFloat(ln.dataset.y)||0;
      // ATTENTION: dataset keys are camelCase (data-link-a -> linkA).
      // With 'link'+'a' nothing was found -- the line stayed put.
      const setz = (ankerId, fwert, idx)=>{
        if(ankerId !== id) return;
        const f = (fwert||'').split(',').map(Number);
        if(f.length !== 2 || !isFinite(f[0]) || !isFinite(f[1])) return;
        pts[idx] = [gx + f[0]*bb.width - lx, gy + f[1]*bb.height - ly];
      };
      setz(ln.dataset.linkA, ln.dataset.linkAf, 0);
      setz(ln.dataset.linkB, ln.dataset.linkBf, pts.length-1);
      pl.setAttribute('points', pts.map(q=>q[0].toFixed(2)+','+q[1].toFixed(2)).join(' '));
    });
  }

  // shared hit computation: nearest point on the path + arc length.
  function pfadTreffer(pl, pt, x0, y0){
    const pts = (pl.getAttribute('points')||'').trim().split(/\\s+/)
                 .map(v=>v.split(',').map(Number)).filter(q=>q.length===2 && isFinite(q[0]));
    if(pts.length < 2) return null;
    const P = {x: pt.x - x0, y: pt.y - y0};
    let best = {d: 1e9, i: 0, t: 0, s: 0}, acc = 0;
    for(let i=0;i<pts.length-1;i++){
      const a = pts[i], b = pts[i+1];
      const vx = b[0]-a[0], vy = b[1]-a[1], L = Math.hypot(vx,vy) || 1e-6;
      let t = ((P.x-a[0])*vx + (P.y-a[1])*vy) / (L*L);
      t = Math.max(0, Math.min(1, t));
      const d = Math.hypot(P.x-(a[0]+vx*t), P.y-(a[1]+vy*t));
      if(d < best.d) best = {d: d, i: i, t: t, s: acc + t*L};
      acc += L;
    }
    return {pts: pts, best: best, gesamt: acc};
  }

  // erasing file strokes (as with the measuring lines): click NEAR
  // ONE END shortens the stroke, a click in the MIDDLE deletes it entirely.
  function strichRadieren(g, pt){
    const pl = g.querySelector('polyline'); if(!pl) return false;
    const x0 = parseFloat(g.dataset.x)||0, y0 = parseFloat(g.dataset.y)||0;
    const P = {x: pt.x - x0, y: pt.y - y0};   // Klick in Objektkoordinaten
    const t = pfadTreffer(pl, pt, x0, y0);
    if(!t || t.best.d > 18) return false;
    const p = t.pts, b = t.best;
    const schnitt = [p[b.i][0] + (p[b.i+1][0]-p[b.i][0])*b.t,
                     p[b.i][1] + (p[b.i+1][1]-p[b.i][1])*b.t];
    const KURZ = 45, setz = q=>pl.setAttribute('points',
      q.map(v=>v[0].toFixed(2)+','+v[1].toFixed(2)).join(' '));
    if(b.s < KURZ) {                       // nahe Anfang: Anfang wegnehmen
      setz([schnitt].concat(p.slice(b.i+1)));
    } else if(t.gesamt - b.s < KURZ) {      // nahe Ende: Ende wegnehmen
      setz(p.slice(0, b.i+1).concat([schnitt]));
    } else {
      // MIDDLE: do NOT delete but CUT THROUGH -- this is an eraser,
      // not a delete tool (the delete rule applies only
      // for measuring lines, not for drawing strokes). The gap is computed
      // here itself (arc length ± radius); `schneideAb` works on
      // the handwriting paths and returns nothing usable here.
      const R = 14;
      const sA = Math.max(0, b.s - R), sB = Math.min(t.gesamt, b.s + R);
      const teil = (von, bis)=>{
        const out = []; let acc = 0;
        for(let i=0;i<p.length-1;i++){
          const a = p[i], c = p[i+1];
          const L = Math.hypot(c[0]-a[0], c[1]-a[1]), s0 = acc, s1 = acc + L;
          acc = s1;
          if(s1 < von || s0 > bis) continue;
          const t0 = (Math.max(von, s0) - s0) / (L || 1);
          const t1 = (Math.min(bis, s1) - s0) / (L || 1);
          if(!out.length) out.push([a[0]+(c[0]-a[0])*t0, a[1]+(c[1]-a[1])*t0]);
          out.push([a[0]+(c[0]-a[0])*t1, a[1]+(c[1]-a[1])*t1]);
        }
        return out;
      };
      const stuecke = [];
      const links = teil(0, sA); if(links.length >= 2) stuecke.push(links);
      const rechts = teil(sB, t.gesamt); if(rechts.length >= 2) stuecke.push(rechts);
      if(!stuecke.length){ g.remove(); return true; }
      stuecke.forEach((st, i)=>{
        let ziel = g;
        if(i > 0){
          ziel = g.cloneNode(true);
          ziel.removeAttribute('data-oid');
          g.parentNode.appendChild(ziel);
        }
        ziel.querySelector('polyline').setAttribute('points',
          st.map(v=>v[0].toFixed(2)+','+v[1].toFixed(2)).join(' '));
      });
    }
    return true;
  }

  // reachable for tests (the handler scope is not readable from outside)
  try{ window.strichRadieren = strichRadieren; }catch(e){}

  function distRadieren(g, pt){
    const pl = g.querySelector('polyline'); if(!pl) return false;
    const x0 = parseFloat(g.dataset.x)||0, y0 = parseFloat(g.dataset.y)||0;
    const pts = (pl.getAttribute('points')||'').trim().split(/\\s+/)
                 .map(v=>v.split(',').map(Number)).filter(p=>p.length===2 && isFinite(p[0]));
    if(pts.length < 2) return false;
    const P = {x: pt.x - x0, y: pt.y - y0};
    let best = {d: 1e9, i: 0, t: 0, s: 0}, acc = 0;
    for(let i=0;i<pts.length-1;i++){
      const a = pts[i], b = pts[i+1];
      const vx = b[0]-a[0], vy = b[1]-a[1], L = Math.hypot(vx,vy) || 1e-6;
      let t = ((P.x-a[0])*vx + (P.y-a[1])*vy) / (L*L);
      t = Math.max(0, Math.min(1, t));
      const d = Math.hypot(P.x-(a[0]+vx*t), P.y-(a[1]+vy*t));
      if(d < best.d) best = {d: d, i: i, t: t, s: acc + t*L};
      acc += L;
    }
    if(best.d > 18) return false;          // not on the line
    const schnitt = [pts[best.i][0] + (pts[best.i+1][0]-pts[best.i][0])*best.t,
                     pts[best.i][1] + (pts[best.i+1][1]-pts[best.i][1])*best.t];
    const KURZ = 45;
    if(best.s < KURZ){                     // am Anfang: Anfang wegnehmen
      distNeu(g, [schnitt].concat(pts.slice(best.i+1)));
    } else if(acc - best.s < KURZ){        // am Ende: Ende wegnehmen
      distNeu(g, pts.slice(0, best.i+1).concat([schnitt]));
    } else {                               // Mitte: Linie loeschen
      g.remove();
    }
    return true;
  }

  svg.addEventListener('pointerdown',evt=>{
    if(frozen()) return;
    // eraser has PRIORITY: in erase mode no tool may grab.
    // The eraser used to sit in pointermove only -- starting the arc at the
    // compass point (where the drawn circle begins) grabbed the COMPASS and
    // kept drawing instead of erasing. Now the pressure alone erases, and
    // all grab branches (handles, compass, arm, jaws) stay out, so the
    // compass cannot be caught by accident.
    if(modus === 'erase'){
      evt.preventDefault();
      // erase only with the button PRESSED (before, it erased
      // just by crossing a spot). The flag
      // `radierZug` is queried in pointermove and cleared in pointerup.
      radierZug.set(svg, true);
      eraseAt(svg, toUser(svg, evt));
      // The pen must keep computing with the eraser too, without
      // clicks on objects switching: only the grab branches stay out.
      try{svg.setPointerCapture(evt.pointerId);}catch(e){}
      return;
    }
    // bar HTML (foreignObject) I handle myself: no drag, no click
    // effect -- otherwise the dropdown of the puzzle bar could not be opened.
    if(evt.target.closest && evt.target.closest('.pz-bar')) return;
    // X-ray layer buttons (only exist for files with MORE THAN TWO
    // layers): a click switches the layer of the device, the device itself
    // stays put -- so no dragging and no object logic.
    const xrknopf = evt.target.closest && evt.target.closest('[data-xrknopf]');
    if(xrknopf){
      const gX = xrknopf.closest('g.obj');
      if(gX){
        const ziel = xrknopf.dataset.xrknopf;
        // multi-layer case: the layers stand inline in the device -> switch
        // visibility. Single-layer case (older files): redirect <use href>.
        const ebenen = gX.querySelectorAll('g.xrayebene');
        if(ebenen.length){
          ebenen.forEach(e=>{ e.style.display =
            (e.dataset.schicht === ziel) ? '' : 'none'; });
        } else {
          const uX = gX.querySelector('.xrayinhalt');
          if(uX){
            uX.setAttribute('href', '#' + ziel);
            uX.setAttributeNS('http://www.w3.org/1999/xlink','xlink:href','#' + ziel);
          }
        }
        gX.querySelectorAll('[data-xrknopf]').forEach(
          b=>b.classList.toggle('aktiv', b === xrknopf));
      }
      evt.preventDefault();
      return;
    }
    // voting widget: only its CONTROLS hold the click -- the
    // widget body stays movable like any other object
    // (one sample: LockStateValue="None"). A blanket .vw guard made the
    // whole widget immovable (7 failures in the interaction test).
    if(evt.target.closest && evt.target.closest(
         '.vw button,.vw input,.vw label,.vw .vw-tbl,.vw .vw-dlg,.vw .vw-chart')) return;
    // stopwatch: the "timer settings" dialog and the message window are handled by
    // the browser itself. Without this exit the drag attaches to the widget
    // and pointerdown preventDefault swallows menu and input.
    if(evt.target.closest && evt.target.closest('.su-dlg,.su-meld')) return;
    // random generator: ALL controls are buttons, no handles --
    // footer, roll, tiles, arrows, paging and the input fields.
    // Without this exit the global drag (preventDefault) swallows the
    // click: the pointer became a drag cursor and "OK" did not react
    // (the click was swallowed).
    if(evt.target.closest && evt.target.closest(
         '.zf-taste,.zf-dreh,.zf-kachel,.zf-pfeil,.zf-blatt,.zf-editfo,.zf-inp')) return;
    // dice cup: the three buttons on the ring (+ / - / gear) are
    // controls, not a handle -- otherwise dragging them would
    // move the cup instead of clicking
    if(evt.target.closest && evt.target.closest('.di-knopf')) return;
    // matching pairs: the whole window is controls (cards, editor, dialogs)
    if(evt.target.closest && evt.target.closest('.mp-win')) return;
    // chart maker: table and footer are controls (typing, clicking), the rest
    // of the window stays draggable -- a blanket .ch-win guard made the whole
    // widget immovable.
    if(evt.target.closest && evt.target.closest('.ch-win .ch-table,.ch-win .ch-foot')) return;
    // calculator: the whole keypad is controls (buttons), no handle
    if(evt.target.closest && evt.target.closest('.ka-win')) return;

    // audio bar: click or drag seeks to that spot. Must stand BEFORE the
    // object logic -- otherwise the grab would count as a click on the widget
    // and the sound would start instead of seeking.
    const awb = evt.target.closest && evt.target.closest('.aw-bar');
    if(awb){
      const gA = klickObjekt(evt, topObj(awb, svg));
      if(gA && gA.dataset.audio){
        evt.preventDefault();
        audioSeek(gA, evt);
        seek.set(svg, {g:gA});
        try{svg.setPointerCapture(evt.pointerId);}catch(e){}
      }
      return;
    }

    // tool icons first: they lie in the SVG and must be switchable
    // even while the pen is active.
    const tool = evt.target.closest && evt.target.closest('[data-tool]');
    if(tool){
      const types = tool.dataset.tool.split(';');
      // pen colour = nib of the icon (data-mine from the icon)
      stiftFarbe = tool.dataset.mine || STIFT_STANDARD;
      // marker and fill colour bring their name along (data-marke /
      // data-fuellfarbe from the type name).
      if(tool.dataset.marke) markerFarbe = tool.dataset.marke;
      if(tool.dataset.fuellfarbe) fuellFarbe = tool.dataset.fuellfarbe;
      if(types.includes('reset')) resetDeck();
      else if(types.includes('wortbank')) wortbankUmschalten();
      else if(types.includes('undo')) zurueck(svgAktiv());
      else if(types.includes('redo')) vor(svgAktiv());
      else if(types.includes('addpage')) seiteNeu();
      else {
        // order = ranking: the first known operating pattern wins
        // (a group may carry several tool nodes).
        const m = types.find(t=>MODI.includes(t));
        // torch and curtain have no button in the bar -- the
        // second click on their icon must switch them off again.
        const um = (m === 'spotlight' || m === 'vorhang');
        setModus(um && m === modus ? 'play' : (m || 'play'));
      }
      evt.preventDefault();
      return;
    }

    // TTS mode: the file provides ONE mode -- here a textbox
    // is clicked and its text read aloud, without movement and without effect
    // (pointerup does not apply here anyway: drag status is missing).
    if(modus==='tts'){
      // textbox = the text object of the file (foreignObject); groups and
      // drawing objects with digits are NO textbox and stay silent.
      const gT = topObj(evt.target, svg);
      const box = gT && gT.querySelector('foreignObject');
      const t = box ? (box.textContent||'').replace(/\\s+/g,' ').trim() : '';
      if(t) sprich(t);
      evt.preventDefault();
      return;
    }

    // eraser: remove handwriting only, no objects
    if(modus==='erase'){
      evt.preventDefault();
      const ptU = toUser(svg, evt);
      // find the nearest line within 18 px YOURSELF -- do not rely on what
      // exactly lies under the finger (a 4-6 px line is hard to hit).
      // First measuring lines (end = shorten, middle = delete),
      // then drawing strokes (end = shorten, middle = CUT THROUGH).
      const naeheste = sel=>[...svg.querySelectorAll(sel)].find(g2=>{
        const x0 = parseFloat(g2.dataset.x)||0, y0 = parseFloat(g2.dataset.y)||0;
        const pl = g2.querySelector('polyline'); if(!pl) return false;
        const t = pfadTreffer(pl, ptU, x0, y0);
        return !!(t && t.best.d < 18);
      });
      const gDist = naeheste('g.obj[data-distlen]');
      if(gDist && distRadieren(gDist, ptU)) return;
      const gStrich = naeheste('g.obj[data-strich]:not([data-distlen])');
      if(gStrich){
        try{ if(strichRadieren(gStrich, ptU)) return; }
        catch(e){ console.error('Strich-Radierer:', e && e.message); }
      }
      eraseAt(svg, ptU);
      try{svg.setPointerCapture(evt.pointerId);}catch(e){}
      return;
    }

    // Distometer mode: pull a red measuring line (with
    // measuring lines use the Distometer pen, not the normal pen).
    if(modus==='dist'){
      evt.preventDefault();
      const NS = 'http://www.w3.org/2000/svg';
      const p0 = toUser(svg, evt);
      const g = document.createElementNS(NS, 'g');
      g.setAttribute('class', 'obj');
      g.dataset.lock = 'None';
      g.dataset.x = p0.x; g.dataset.y = p0.y;
      g.dataset.distlen = '0';
      g.setAttribute('transform',
        `translate(${p0.x.toFixed(3)},${p0.y.toFixed(3)})`);
      const pl = document.createElementNS(NS, 'polyline');
      pl.setAttribute('fill', 'none');
      pl.setAttribute('stroke', '#d40000');
      pl.setAttribute('stroke-width', '4');
      pl.setAttribute('stroke-linecap', 'round');
      pl.setAttribute('stroke-linejoin', 'round');
      pl.setAttribute('points', '0,0');
      g.appendChild(pl);
      svg.appendChild(g);
      distZug.set(svg, {g: g, pts: [[0, 0]], pl: pl});
      try{svg.setPointerCapture(evt.pointerId);}catch(e){}
      return;
    }

    // read with me: the click moves NO object -- it sets the reading mark.
    // click on a word -> mark there; click on empty space -> next.
    if(modus==='read'){
      evt.preventDefault();
      const lw = evt.target.closest && evt.target.closest('.lm-wort');
      if(lw){
        const i = lmListe.indexOf(lw);
        if(i >= 0) lmMark(i);
      } else {
        lmMark(lmIdx+1);
      }
      return;
    }

    // filled gap: a click returns the word to the word bank -- otherwise
    // a wrongly placed word could not be corrected.
    const luF = evt.target.closest && evt.target.closest('.luecke.hat-wort');
    if(luF && wb && !wb.hidden){
      evt.preventDefault();
      if(wbZurueck(luF)) return;
    }

    // torch: dragging moves the opening -- whether one grabs the hole
    // or touches the black area.
    // addition: touching the EDGE of the circle changes the
    // SIZE -- the circle stays circular (only the radius grows).
    if(modus==='spotlight'){
      evt.preventDefault();
      const ue = UEBER.get(svg);
      if(ue && ue.loch){
        const p = toUser(svg, evt);
        const cx = parseFloat(ue.loch.getAttribute('cx')) || 0;
        const cy = parseFloat(ue.loch.getAttribute('cy')) || 0;
        const r  = parseFloat(ue.loch.getAttribute('r')) || SPOT_R;
        const amRand = Math.abs(Math.hypot(p.x - cx, p.y - cy) - r) <= SPOT_RAND;
        spotZug.set(svg, {art: amRand ? 'rand' : 'mitte',
                          x0: p.x, y0: p.y, cx: cx, cy: cy, r: r});
        try{svg.setPointerCapture(evt.pointerId);}catch(e){}
      }
      return;
    }

    // curtain: dragging pushes the cloth -- horizontally AND vertically.
    if(modus==='vorhang'){
      evt.preventDefault();
      const ue = UEBER.get(svg);
      if(ue && ue.tuch){
        const p = toUser(svg, evt);
        vorZug.set(svg, {x0: p.x, y0: p.y,
                         xStart: ue.x || 0, yStart: ue.y || 0});
        try{svg.setPointerCapture(evt.pointerId);}catch(e){}
      }
      return;
    }

    // Delete: remove the tapped object -- with history, i.e. undoable.
    if(modus==='delete'){
      evt.preventDefault();
      const z = topObj(evt.target, svg);
      if(z && z.parentNode){ merk(svg); z.remove(); merk(svg); }
      return;
    }

    // ClozeMode: word -> gap (word into the word bank), a click on the gap
    // puts it back.
    if(modus==='cloze'){
      const sp = evt.target.closest && evt.target.closest('.luecke');
      if(sp){ evt.preventDefault(); clozeZurueck(sp); merk(svg); return; }
      if(clozeMachen(evt)){ evt.preventDefault(); merk(svg); return; }
    }

    // CreateText: a click creates a text field (no dragging needed).
    if(modus==='text'){
      evt.preventDefault();
      textNeu(svg, toUser(svg, evt));
      merk(svg);
      return;
    }

        // protractor: first stroke = vertex -> first leg, second stroke =
    // second leg; then the angle stands with its degree value.
    if(modus==='winkel'){
      evt.preventDefault();
      const p = toUser(svg, evt);
      let wz = winkelZug.get(svg);
      if(!wz){
        const g = winkelNeu(svg, p);
        wz = {g: g, l1: winkelSchenkel(g), l2: null,
              scheitel: p, p1: p, p2: null, phase: 1};
        winkelZug.set(svg, wz);
      } else if(wz.phase === 2 && !wz.l2){
        wz.l2 = winkelSchenkel(wz.g);
        wz.p2 = p;
      }
      try{svg.setPointerCapture(evt.pointerId);}catch(e){}
      return;
    }

    // drawing instead of moving: pen, highlighter and shape recognition all
    // lay a path into the g.ink level. They differ only in
    // stroke width/opacity -- and in what happens on release
    // (shape recognition replaces the path with the clean shape).
    if(modus==='pen'||modus==='marker'||modus==='erkennung'){
      const layer = svg.querySelector('g.ink');
      if(!layer) return;
      evt.preventDefault();
      const art = modus, marke = (art==='marker');
      // drawing aid: close to the ruler edge -> the stroke runs along the ruler
      const roh = toUser(svg,evt);
      // drawing aid: ruler edge OR tool edge (set square)
      const f = linealFuehrung(svg, roh) || wzFuehrung(svg, roh);
      const p = f ? (f.wz ? wzPunkt(f, roh) : linealPunkt(f, roh)) : roh;
      const path = document.createElementNS('http://www.w3.org/2000/svg','path');
      path.setAttribute('d', `M${p.x.toFixed(2)},${p.y.toFixed(2)}`);
      path.setAttribute('fill','none');
      path.setAttribute('stroke', marke ? markerFarbe : stiftFarbe);
      path.setAttribute('stroke-width', marke ? '18' : '3.5');
      path.setAttribute('stroke-linecap', marke ? 'butt' : 'round');
      path.setAttribute('stroke-linejoin','round');
      if(marke) path.setAttribute('opacity','0.42');
      path._punkte = [[p.x, p.y]];
      layer.appendChild(path);
      ink.set(svg,{path, d:`M${p.x.toFixed(2)},${p.y.toFixed(2)}`, f, art});
      try{svg.setPointerCapture(evt.pointerId);}catch(e){}
      return;
    }

    // fill (RedFill/GreenFill/BlueFill/BlackFill): the click colours the
    // hit area. Lines and images have no area -- there
    // deliberately nothing happens (in Easiteach neither).
    if(modus==='fuellen'){
      evt.preventDefault();
      // search geometrically first (shapes without fill are transparent inside),
      // otherwise the hit element (stroke, filled area).
      const zt = fuellZiel(svg, evt) || evt.target;
      const tag = (zt && zt.tagName ? zt.tagName.toLowerCase() : '');
      if(['polygon','path','rect','ellipse','circle'].includes(tag)
         && !zt.closest('defs') && !zt.classList.contains('pflaeche')){
                // remember the old fill -- reset restores it.
        if(!zt.dataset.fillAlt) zt.dataset.fillAlt = zt.getAttribute('fill') || '';
        zt.setAttribute('fill', fuellFarbe);
        if(!zt.getAttribute('fill-opacity')) zt.setAttribute('fill-opacity','1');
        zt.dataset.gefuellt = '1';
        merk(svg);
      }
      return;
    }

    // draw shapes (StraightLine/SquareShape/CircleShape): dragging creates a
    // new object with the same build-up as a file object -- afterwards it is
    // movable, fillable and vanishes on reset.
    if(modus==='linie'||modus==='rechteck'||modus==='kreis'){
      evt.preventDefault();
      const NS = 'http://www.w3.org/2000/svg';
      const p0 = toUser(svg, evt);
      const g = document.createElementNS(NS, 'g');
      g.setAttribute('class', 'obj');
      g.dataset.lock = 'None';
      g.dataset.neu = modus;                 // Herkunft (fuer Tests/Radierer)
      g.dataset.x = p0.x; g.dataset.y = p0.y;
      g.setAttribute('transform',
        `translate(${p0.x.toFixed(3)},${p0.y.toFixed(3)})`);
      const geo = document.createElementNS(
        NS, modus==='linie' ? 'line' : (modus==='rechteck' ? 'rect' : 'ellipse'));
      geo.setAttribute('fill', 'none');
      geo.setAttribute('stroke', stiftFarbe);
      geo.setAttribute('stroke-width', '3.5');
      geo.setAttribute('stroke-linecap', 'round');
      g.appendChild(geo);
      svg.appendChild(g);
      formZug.set(svg, {g: g, geo: geo, art: modus, p0: p0});
      try{svg.setPointerCapture(evt.pointerId);}catch(e){}
      return;
    }

    // transformation handle: handle first (it lies outside the g.obj levels),
    // but only after pen/eraser -- in those modes drawing continues.
    const gr = evt.target.closest && evt.target.closest('[data-griff]');
    if(gr){
      // handles are usable WITHOUT prior selection (ruler icons);
      // overlay handles (transformation switch) belong to the selected object.
      const ga = (svg._aktiv && svg._aktiv.contains(gr)) ? svg._aktiv
               : (topObj(gr, svg) || svg._aktiv);
      if(!ga) return;
      svg._aktiv = ga;
      evt.preventDefault();
      const pg = toUser(svg, evt);
      const w0 = +ga.dataset.w || 0, h0 = +ga.dataset.h || 0;
      const xg0 = +ga.dataset.x, yg0 = +ga.dataset.y, rot0 = +(ga.dataset.rot || 0);
      const a0 = rot0 * Math.PI / 180, ca0 = Math.cos(a0), sa0 = Math.sin(a0);
      // pivot: the "upper 0" of the ruler, otherwise the object centre.
      const rl = gr.dataset.griff === 'rlin';
      const plx = rl ? (+ga.dataset.px || w0 / 2) : w0 / 2;
      const ply = rl ? (+ga.dataset.py || h0 / 2) : h0 / 2;
      trag.set(svg, {g:ga, art:gr.dataset.griff, x0:pg.x, y0:pg.y,
                     rot0, skal0:+(ga.dataset.skal||1), w0, xg0, yg0, plx, ply,
                     rtx0:+(ga.dataset.rtx||0),
                     psx: xg0 + (plx - w0/2)*ca0 - (ply - h0/2)*sa0,
                     psy: yg0 + (plx - w0/2)*sa0 + (ply - h0/2)*ca0});
      try{svg.setPointerCapture(evt.pointerId);}catch(e){}
      return;
    }
    // compass: grab the point (A) or the needle (C)
    const zt = (evt.target.closest
                ? evt.target.closest('[data-zk-tip],[data-zk-needle]') : null);
    if(zt){
      const gz = zt.closest('g.obj');
      if(gz){
        evt.preventDefault();
        const pz = toUser(svg, evt);
        const m = zkMitte(gz);
        const a0 = Math.atan2(pz.y - m.y, pz.x - m.x) * 180 / Math.PI;
        zkZug.set(svg, {g: gz, art: (zt.dataset.zkTip ? 'bogen' : 'radius'),
                        mitte: m, x0p: pz.x, y0p: pz.y,
                        a0: a0, aLast: a0, d: 0,
                        r: (m.x - (+gz.dataset.x)) * (+(gz.dataset.skal) || 1),
                        w0: +gz.dataset.w, pfad: null});
        try{svg.setPointerCapture(evt.pointerId);}catch(e){}
        return;
      }
    }
        // protractor: grab the measuring arm
    const ma = (evt.target.closest ? evt.target.closest('[data-mm-arm]') : null);
    if(ma){
      const gm = ma.closest('g.obj');
      if(gm){
        evt.preventDefault();
        armZug.set(svg, {g: gm, aLast: mmWinkel(gm, toUser(svg, evt)), k: 0});
        try{svg.setPointerCapture(evt.pointerId);}catch(e){}
        return;
      }
    }
    // calliper: grab a jaw (before the object movement!)
    const jb = (evt.target.closest ? evt.target.closest('[data-cp-backe]') : null);
    if(jb){
      const gj = jb.closest('g.obj');
      if(gj){
        evt.preventDefault();
        const pj = toUser(svg, evt);
        jawZug.set(svg, {g: gj, b: jb, x0: pj.x, y0: pj.y,
                         lo0: +gj.dataset.cpLo, ro0: +gj.dataset.cpRo,
                         rot: (+(gj.dataset.rot) || 0) * Math.PI / 180,
                         base: parseFloat(jb.dataset.off) || 0});
        try{svg.setPointerCapture(evt.pointerId);}catch(e){}
        return;
      }
    }
    const g0 = topObj(evt.target, svg);
    if(!g0){                                   // leere Flaeche: Auswahl aufheben
      if(svg._aktiv){ svg._aktiv = null; griffeRendern(svg, null); }
      return;
    }
    const art0 = passtGriffe(g0);              // auswaehlen => Griffe zeigen
    if(art0){ svg._aktiv = g0; griffeRendern(svg, g0); }
    else if(svg._aktiv && svg._aktiv !== g0){ svg._aktiv = null; griffeRendern(svg, null); }
    const lock = g0.dataset.lock;
    // locked objects can still have click effects (tapping numbers,
    // switching structures on/off) -- they just may not be moved.
    // The innermost object with a behaviour is checked: in a sample file the
    // audio widget lies in a (locked) group.
    const klickbar = wirkung(klickObjekt(evt, g0));
    if(lock==='Lock' && !klickbar && !art0) return;
    evt.preventDefault();
    const p = toUser(svg,evt);
    // do NOT clone yet and do not bring forward yet: only when the finger
    // really moves. Otherwise every click on a tile creates a
    // copy, and the click effect (invert colour) would be unreachable.
    // No preventDefault and no setPointerCapture here:
    // both would prevent the click effect on release.
    drag.set(svg,{g:g0,lock,x0:p.x,y0:p.y,moved:false,pending:lock==='Clone',
                  bewegbar:(lock!=='Lock' && lock!=='AllowRotation'),
                  drehbar:(lock==='AllowRotation' && !TRF),
                  bx:parseFloat(g0.dataset.x),by:parseFloat(g0.dataset.y)});
  });

  svg.addEventListener('pointermove',evt=>{
    const sk = seek.get(svg);
    if(sk){ evt.preventDefault(); audioSeek(sk.g, evt); return; }
    const zz = zkZug.get(svg);
    if(zz){
      evt.preventDefault();
      const pz = toUser(svg, evt);
      if(zz.art === 'bogen'){
        const a1 = Math.atan2(pz.y - zz.mitte.y, pz.x - zz.mitte.x) * 180 / Math.PI;
        // COUNT the angle along: normalise the movement from step to step
        // to -180..180 and sum it up, then clamp at one full turn.
        // This way a finished circle stays, even if the finger keeps pulling.
        let step = a1 - zz.aLast;
        while(step > 180) step -= 360;
        while(step < -180) step += 360;
        zz.aLast = a1;
        const neu = zz.d + step;
        zz.d = Math.max(-360, Math.min(360, neu));
        // tip follows the finger: start position points left (180 degrees).
        zz.g.dataset.rot = (a1 - 180).toFixed(2);
        setObjTransform(zz.g);
        if(!zz.pfad){
          const layer = svg.querySelector('g.ink');
          if(!layer) return;
          zz.pfad = document.createElementNS('http://www.w3.org/2000/svg', 'path');
          zz.pfad.setAttribute('fill', 'none');
          zz.pfad.setAttribute('stroke', stiftFarbe);
          zz.pfad.setAttribute('stroke-width', '3.5');
          zz.pfad.setAttribute('stroke-linecap', 'round');
          zz.pfad.setAttribute('class', 'strich');
          layer.appendChild(zz.pfad);
        }
        zkBogen(zz.pfad, zz.mitte, zz.r, zz.a0, zz.d);
        return;
      }
      // radius: distance needle -> finger, the needle stays
      const rn = Math.hypot(pz.x - zz.mitte.x, pz.y - zz.mitte.y);
      const wn = Math.max(60, Math.min(4096, rn * 2));
      zz.g.dataset.w = wn.toFixed(2);
      zz.g.dataset.x = (zz.mitte.x - wn / 2).toFixed(3);
      zz.g.dataset.y = (zz.mitte.y - (+zz.g.dataset.h) / 2).toFixed(3);
      const zeich = zz.g.querySelector('.zk-zeichnung');
      const w0 = +zz.g.dataset.zkW0 || zz.w0;
      if(zeich && w0 > 0)
        zeich.setAttribute('transform', 'scale(' + (wn / w0).toFixed(4) + ',1)');
      setObjTransform(zz.g);
      if(svg._aktiv === zz.g) griffeRendern(svg, zz.g);
      return;
    }
    const am = armZug.get(svg);
    if(am){
      evt.preventDefault();
      const g = am.g;
      const w = mmWinkel(g, toUser(svg, evt));
      // The bubble shows the SCALE VALUE at the arm tip (photo: arm
      // to 330, bubble 330). Summing up the rotation is wrong:
      // came from a wrongly read zero position (0 on the right) -- the value ran
      // against the hand ("the display shows the wrong value").
      mmSetzen(g, w);
      return;
    }
    const jz = jawZug.get(svg);
    if(jz){
      evt.preventDefault();
      const pj = toUser(svg, evt);
      const dx = (pj.x - jz.x0) * Math.cos(jz.rot) + (pj.y - jz.y0) * Math.sin(jz.rot);
      let lo = jz.lo0, ro = jz.ro0;
      if(jz.b.dataset.cpBacke === 'l') lo = jz.lo0 + dx; else ro = jz.ro0 + dx;
      // The clear width must not become negative (jaws touch).
      if(ro - lo - 108 < 0){
        if(jz.b.dataset.cpBacke === 'l') lo = ro - 108; else ro = lo + 108;
      }
      jz.g.dataset.cpLo = lo; jz.g.dataset.cpRo = ro;
      const off = (jz.b.dataset.cpBacke === 'l') ? lo : ro;
      jz.b.setAttribute('transform', 'translate(' + (off - jz.base).toFixed(2) + ',0)');
      cpWertSetzen(jz.g);
      return;
    }
    if(modus==='erase'){
      // erase only with the button pressed
      if(!radierZug.get(svg)) return;
      evt.preventDefault();
      eraseAt(svg, toUser(svg, evt));
      return;
    }
    // torch: the opening moves with the drag (not with mere
    // pointing -- otherwise it could not be held on the board).
    const sz = spotZug.get(svg);
    if(sz){
      evt.preventDefault();
      const ue = UEBER.get(svg);
      if(ue && ue.loch){
        const p = toUser(svg, evt);
        const vb = svg.viewBox.baseVal || {width:1024, height:576};
        const W = vb.width || 1024, H = vb.height || 576;
        if(sz.art === 'rand'){
          // size: distance from the centre -- always round, the centre
          // stays. Lower limit 20 px, upper limit the page diagonal.
          const r = Math.max(20, Math.min(Math.hypot(W, H),
                                          Math.hypot(p.x - sz.cx, p.y - sz.cy)));
          ue.loch.setAttribute('r', r.toFixed(1));
        } else {
          const cx = Math.max(0, Math.min(W, sz.cx + (p.x - sz.x0)));
          const cy = Math.max(0, Math.min(H, sz.cy + (p.y - sz.y0)));
          ue.loch.setAttribute('cx', cx.toFixed(1));
          ue.loch.setAttribute('cy', cy.toFixed(1));
        }
      }
      return;
    }
    const vz = vorZug.get(svg);
    if(vz){
      evt.preventDefault();
      const ue = UEBER.get(svg);
      if(ue && ue.tuch){
        const p = toUser(svg, evt);
        const vb = svg.viewBox.baseVal || {width:1024, height:576};
        const W = vb.width || 1024, H = vb.height || 576;
        const dx = p.x - vz.x0, dy = p.y - vz.y0;
        // The curtain runs ONLY horizontally OR
        // vertically -- no diagonal travel. The first stretch of the drag
        // decides the direction and it then stays fixed (like a curtain in a
        // rail); so a diagonal drag does not tilt into both axes.
        if(!vz.achse){
          if(Math.abs(dx) < 3 && Math.abs(dy) < 3) return;
          vz.achse = (Math.abs(dx) >= Math.abs(dy)) ? 'x' : 'y';
        }
        const x = (vz.achse === 'x') ? vz.xStart + dx : vz.xStart;
        const y = (vz.achse === 'y') ? vz.yStart + dy : vz.yStart;
        ue.x = x; ue.y = y;
        ue.tuch.setAttribute('x', x.toFixed(1));
        ue.tuch.setAttribute('y', y.toFixed(1));
        // pulled fully aside (no overlap left) -> the curtain closes.
        if(Math.abs(x) >= W || Math.abs(y) >= H){
          vorZug.delete(svg);
          setModus('play');
        }
      }
      return;
    }
    const wzM = winkelZug.get(svg);
    if(wzM){
      evt.preventDefault();
      const p = toUser(svg, evt);
      const dx = p.x - wzM.scheitel.x, dy = p.y - wzM.scheitel.y;
      if(wzM.phase === 1){
        wzM.p1 = p;
        wzM.l1.setAttribute('x2', dx.toFixed(2));
        wzM.l1.setAttribute('y2', dy.toFixed(2));
      } else if(wzM.l2){
        wzM.p2 = p;
        wzM.l2.setAttribute('x2', dx.toFixed(2));
        wzM.l2.setAttribute('y2', dy.toFixed(2));
      }
      return;
    }
    const dz = distZug.get(svg);
    if(dz){
      evt.preventDefault();
      const p = toUser(svg, evt);
      const gx = parseFloat(dz.g.dataset.x)||0, gy = parseFloat(dz.g.dataset.y)||0;
      const rel = [p.x - gx, p.y - gy];
      const last = dz.pts[dz.pts.length-1];
      if(Math.hypot(rel[0]-last[0], rel[1]-last[1]) < 2) return;
      dz.pts.push(rel);
      dz.pl.setAttribute('points',
        dz.pts.map(q=>q[0].toFixed(2)+','+q[1].toFixed(2)).join(' '));
      return;
    }
    // shape drag: the new object grows with the finger.
    const fz = formZug.get(svg);
    if(fz){
      evt.preventDefault();
      const p = toUser(svg, evt);
      const dx = p.x - fz.p0.x, dy = p.y - fz.p0.y;
      if(fz.art === 'linie'){
        fz.geo.setAttribute('x2', dx.toFixed(2));
        fz.geo.setAttribute('y2', dy.toFixed(2));
      } else {
        const x = Math.min(p.x, fz.p0.x), y = Math.min(p.y, fz.p0.y);
        const w = Math.abs(dx), h = Math.abs(dy);
        fz.g.dataset.x = x; fz.g.dataset.y = y;
        fz.g.dataset.w = w; fz.g.dataset.h = h;
        fz.g.setAttribute('transform',
          `translate(${x.toFixed(3)},${y.toFixed(3)})`);
        if(fz.art === 'rechteck'){
          fz.geo.setAttribute('x','0'); fz.geo.setAttribute('y','0');
          fz.geo.setAttribute('width', w.toFixed(2));
          fz.geo.setAttribute('height', h.toFixed(2));
        } else {
          fz.geo.setAttribute('cx',(w/2).toFixed(2));
          fz.geo.setAttribute('cy',(h/2).toFixed(2));
          fz.geo.setAttribute('rx',(w/2).toFixed(2));
          fz.geo.setAttribute('ry',(h/2).toFixed(2));
        }
      }
      return;
    }
    const it = ink.get(svg);
    if(it){
      evt.preventDefault();
      const roh = toUser(svg,evt);
      const q = it.f ? (it.f.wz ? wzPunkt(it.f, roh) : linealPunkt(it.f, roh))
                     : roh;                            // am Lineal/Dreieck entlang
      it.d += ` L${q.x.toFixed(2)},${q.y.toFixed(2)}`;
      it.path._punkte.push([q.x, q.y]);
      it.path.setAttribute('d', it.d);
      return;
    }
    // transformation gesture (handle): rotate/scale about the object centre
    const tg = trag.get(svg);
    if(tg){
      evt.preventDefault();
      const p = toUser(svg, evt);
      const g = tg.g;
      if(tg.art === 'laenge'){
        // adjust the length: the left (zero) end stays, the handle follows.
        const a = tg.rot0 * Math.PI / 180, ax = Math.cos(a), ay = Math.sin(a);
        const dd = (p.x - tg.x0) * ax + (p.y - tg.y0) * ay;
        const dmin = (+g.dataset.x0 || 34) + (+g.dataset.cm || 50)
                   + 2 * ((+g.dataset.gw || 45) + (+g.dataset.gr || 37)) + 10;
        const wn = Math.min(4096, Math.max(dmin, tg.w0 + dd));
        const dm = (wn - tg.w0) / 2;
        // keep the edge (0|h/2) stable: side = (x,y) + M + R(P-M), and M
        // grows with dm along the axis -> shift by (R-I)*(dm,0).
        g.dataset.x = (tg.xg0 + dm * (ax - 1)).toFixed(3);
        g.dataset.y = (tg.yg0 + dm * ay).toFixed(3);
        g.dataset.w = wn.toFixed(3);
        setObjTransform(g);
        // pill and handle belong to the body: follow the width, drag the
        // handle group cumulatively along (the graphic is built for the start width
        // -- without that only the scale stayed at the old place when extending).
        const pill = g.querySelector('.rpill');
        if(pill) pill.setAttribute('width', wn.toFixed(2));
        const rg = g.querySelector('.rgrip');
        if(rg){
          // rtx0 = offset at the start of the gesture; NOT from the last
          // pointermove (otherwise every drag accumulates twice).
          const t1 = tg.rtx0 + (wn - tg.w0);
          g.dataset.rtx = t1.toFixed(2);
          rg.setAttribute('transform', 'translate(' + t1.toFixed(2) + ',0)');
        }
        rulerSkala(g);
        return;
      }
      if(tg.art === 'rlin'){
        // rotate about the "upper 0": the pivot stays put in page coordinates.
        const a1 = Math.atan2(tg.y0 - tg.psy, tg.x0 - tg.psx);
        const a2 = Math.atan2(p.y - tg.psy, p.x - tg.psx);
        const nr = tg.rot0 + (a2 - a1) * 180 / Math.PI;
        const h0 = +g.dataset.h;
        const vx = tg.plx - tg.w0 / 2, vy = tg.ply - h0 / 2;
        const ao = tg.rot0 * Math.PI / 180, an = nr * Math.PI / 180;
        const ox = vx * Math.cos(ao) - vy * Math.sin(ao);
        const oy = vx * Math.sin(ao) + vy * Math.cos(ao);
        const nx = vx * Math.cos(an) - vy * Math.sin(an);
        const ny = vx * Math.sin(an) + vy * Math.cos(an);
        g.dataset.x = (tg.xg0 + ox - nx).toFixed(3);
        g.dataset.y = (tg.yg0 + oy - ny).toFixed(3);
        g.dataset.rot = nr.toFixed(2);
        setObjTransform(g);
        return;
      }
      const cx = +g.dataset.x + (+g.dataset.w)/2;
      const cy = +g.dataset.y + (+g.dataset.h)/2;
      if(tg.art === 'cplaenge'){
        // Only the bar grows (the jaws are fixed); the value box stays
        // centred, the handle moves to the new end.
        const a = tg.rot0 * Math.PI / 180;
        const dd = (p.x - tg.x0) * Math.cos(a) + (p.y - tg.y0) * Math.sin(a);
        const wn = Math.min(4096, Math.max(140, tg.w0 + dd));
        g.dataset.w = wn.toFixed(2);
        const bu = g.querySelector('.cp-balken');
        if(bu) bu.setAttribute('width', wn.toFixed(2));
        const ka = g.querySelector('.cp-kasten');
        if(ka) ka.setAttribute('transform',
                  'translate(' + ((wn - tg.w0) / 2).toFixed(2) + ',0)');
        const gp = g.querySelector('.cpgrip');
        if(gp) gp.setAttribute('transform',
                  'translate(' + (wn - tg.w0).toFixed(2) + ',0)');
        griffeRendern(svg, g);
        return;
      }
      if(tg.art === 'dreh'){
        const a1 = Math.atan2(tg.y0 - cy, tg.x0 - cx);
        const a2 = Math.atan2(p.y - cy, p.x - cx);
        g.dataset.rot = (tg.rot0 + (a2 - a1) * 180 / Math.PI).toFixed(2);
      } else {
        const d0 = Math.hypot(tg.x0 - cx, tg.y0 - cy) || 1;
        const d  = Math.hypot(p.x - cx, p.y - cy);
        g.dataset.skal = Math.min(10, Math.max(0.1,
                           tg.skal0 * d / d0)).toFixed(4);
      }
      setObjTransform(g);
      griffeRendern(svg, g);
      return;
    }
    const st = drag.get(svg); if(!st) return;
    evt.preventDefault();
    const p = toUser(svg,evt);
    if(!st.moved){
      if(!st.bewegbar && !st.drehbar) return;                      // fixiert: kein Ziehen
      if(Math.abs(p.x-st.x0) < 4 && Math.abs(p.y-st.y0) < 4) return;   // no click yet
      st.moved = true;
      evt.preventDefault();
      try{svg.setPointerCapture(evt.pointerId);}catch(e){}   // erst jetzt fangen
      if(st.drehbar){
        // AllowRotation: turn by the body, about the object centre.
        st.g.style.cursor='grabbing';
        st.cx = +st.g.dataset.x + (+st.g.dataset.w)/2;
        st.cy = +st.g.dataset.y + (+st.g.dataset.h)/2;
        st.aLast = Math.atan2(st.y0 - st.cy, st.x0 - st.cx) * 180 / Math.PI;
        st.rot = +(st.g.dataset.rot || 0);
        drehUm(st, svg, p);
        return;
      }
      if(st.pending){
        // one source, many clones: afterwards the copy is a normal
        // movable object and does NOT clone further.
        const c = st.g.cloneNode(true);
        c.dataset.clone = '1';
        c.dataset.lock = 'None';
        c.style.cursor = 'grab';
        // give it its own identity and redirect self-references -- otherwise
        // the copy switches the effect of the ORIGINAL instead of its own.
        const alt = st.g.dataset.oid;
        if(alt){
          const neu = 'k' + Math.random().toString(36).slice(2, 10);
          c.dataset.oid = neu;
          c.querySelectorAll('[data-oid="' + alt + '"]').forEach(n=>{ n.dataset.oid = neu; });
          if(c.dataset.effektAuf === alt) c.dataset.effektAuf = neu;
          c.querySelectorAll('[data-effekt-auf="' + alt + '"]').forEach(n=>{
            n.dataset.effektAuf = neu;
          });
        }
        c.dataset.z = st.g.dataset.z || '';   // copy inherits the z level
        nachVorn(c, svg);
        st.g = c;
      }
      // NOT bring forward: board software
      // lives on every object having a FIXED order relative to all others.
      // "Bring in front of another" must be an active decision
      // (ObjectOrder/layer game, cloning) -- not the consequence of a
      // touching. Every move raised the object within its
      // level forward and thereby tipped tasks like the Magic Box (the
      // blue card no longer covered the opposites).
      st.g.style.cursor='grabbing';
    }
    if(st.drehbar){
      drehUm(st, svg, p);
      return;
    }
    let nx = st.bx + (p.x-st.x0), ny = st.by + (p.y-st.y0);
    if(st.lock==='LockVertical')   ny = st.by;
    if(st.lock==='LockHorizontal') nx = st.bx;
    st.g.dataset.x = nx; st.g.dataset.y = ny;
    st.g.setAttribute('transform', st.g.getAttribute('transform')
      .replace(/translate\\([^)]*\\)/, `translate(${nx.toFixed(3)},${ny.toFixed(3)})`));
    // X-ray device: the layer content stays at its page position, only the
    // window moves -- hence follow with the counter-translation.
    linkFolgen(svg, st.g);
    const xin = st.g.querySelector('.xrayinhalt');
    if(xin){
      xin.setAttribute('transform',
        `translate(${(-nx).toFixed(3)},${(-ny).toFixed(3)})`);
      // multi-layer case: the clip is in page coordinates -> drag along.
      const cx0 = xin.dataset.cx, cy0 = xin.dataset.cy;
      if(cx0 !== undefined){
        const cp = st.g.querySelector('clipPath');
        const fo = cp && cp.firstElementChild;
        if(fo && fo.tagName.toLowerCase() === 'circle'){
          fo.setAttribute('cx', (nx + (+cx0)).toFixed(3));
          fo.setAttribute('cy', (ny + (+cy0)).toFixed(3));
        } else if(fo){
          fo.setAttribute('x', (nx + (+cx0)).toFixed(3));
          fo.setAttribute('y', (ny + (+cy0)).toFixed(3));
        }
      }
    }
    if(svg._aktiv === st.g && (TRF || st.g.dataset.werkzeug))
      griffeRendern(svg, st.g);
  });

  svg.addEventListener('pointerup',evt=>{
    radierZug.delete(svg);                  // Radierstrich beenden
    const dzU = distZug.get(svg);
    if(dzU){
      distZug.delete(svg);
      if(dzU.pts.length < 2){ dzU.g.remove(); return; }
      distNeu(dzU.g, dzU.pts);
      merk(svg);
      return;
    }
    if(seek.get(svg)){ seek.delete(svg); drag.delete(svg); return; }
    if(spotZug.get(svg)){ spotZug.delete(svg); return; }
    if(vorZug.get(svg)){ vorZug.delete(svg); return; }
    const wzU = winkelZug.get(svg);
    if(wzU){
      if(wzU.phase === 1){ wzU.phase = 2; }
      else { winkelFertig(svg, wzU); winkelZug.delete(svg); merk(svg); }
      return;
    }
    const fzU = formZug.get(svg);
    if(fzU){ formZug.delete(svg); formFertig(fzU); merk(svg); return; }
    const itU = ink.get(svg);
    ink.delete(svg);
    // shape recognition: on release the scribble becomes the clean shape.
    // The pause Easiteach waits for is the release here --
    // without a timer the operation stays predictable.
    if(itU && itU.art === 'erkennung'){ erkennen(svg, itU.path); merk(svg); return; }
    if(itU) merk(svg);                      // Handschrift/Textmarker
    if(zkZug.get(svg)){
      const zz = zkZug.get(svg);
      zkZug.delete(svg);
      if(svg._aktiv === zz.g) griffeRendern(svg, zz.g);
      merk(svg);
      return;
    }
    if(armZug.get(svg)){ armZug.delete(svg); merk(svg); return; }
    if(jawZug.get(svg)){ jawZug.delete(svg); merk(svg); return; }
    if(trag.get(svg)){ trag.delete(svg); return; }   // Griffgeste: kein Klick-Effekt
    const st = drag.get(svg); if(!st) return;
    if(st.moved){
      st.g.style.cursor='';
      merk(svg);
    } else if(evt.target.closest && evt.target.closest('.cp-wert')){
      cpBearbeiten(evt.target.closest('.cp-wert'));
    } else if(evt.target.closest && evt.target.closest('.distlabel')){
      // Distometer: a click on the value box changes the value.
      distBearbeiten(evt.target.closest('.distlabel'));
    } else if(modus==='play' && evt.target.closest && evt.target.closest('.pz')){
      // puzzle: a click reveals AND covers again (toggle), as in the
      // original -- a click on an empty spot brings the piece back.
      const z=evt.target.closest('.pz'), t=pzTreffer(z,evt);
      if(t) pzSetzen(z, t, t.dataset.off!=='1');
    } else if(modus==='play'){
      // Only objects WITH a behaviour switch: otherwise a mere click on an
      // effectless object would switch on inverting (filter without reason).
      // The target is the innermost object with a behaviour (audio in a group).
      const gk = klickObjekt(evt, st.g);
      if(wirkung(gk)){ applyEffect(gk, svg); merk(svg); }   // click, no movement
    }
    drag.delete(svg);
  });
  svg.addEventListener('pointercancel',()=>{ink.delete(svg); drag.delete(svg); trag.delete(svg); seek.delete(svg); radierZug.delete(svg);});
});

setModus('play');


// ---------------------------------------------------------------- PictureReveal
// tile cover over the page image: click a tile -> gone -> the section
// below visible. Grid/size come from the state (data attrs); after
// a level change it is recomputed and the edges are NEWLY created (exactly like
// recalculatePieces of the original), after a shape change only tabs <-> straight.
// ------------------------------------------ Stoppuhr (TimerWidget)
// The second hand follows the DISPLAYED value; when counting down it runs
// value smaller, so it turns backwards by itself:
// "timer -> backwards"). Digital display: MM.SS with seven-segment
// digits, switched via the dialog.
const SU_SEG={0:'abcdef',1:'bc',2:'abged',3:'abgcd',4:'fgbc',5:'afgcd',
              6:'afgedc',7:'abc',8:'abcdefg',9:'abfgcd'};
const SU_AUDIO={};
function suTon(name){
  if(!name || name==='none') return null;
  if(!SU_AUDIO[name]){
    const el=document.querySelector('script[data-suton="'+name+'"]');
    if(!el) return null;
    const a=new Audio('data:audio/wav;base64,'+el.textContent.trim());
    a.loop=true; a.volume=0.9;
    SU_AUDIO[name]=a;
  }
  return SU_AUDIO[name];
}
function suTonAus(){
  for(const k in SU_AUDIO){
    try{SU_AUDIO[k].pause(); SU_AUDIO[k].currentTime=0;}catch(e){}
  }
}
function suTonAn(name){
  suTonAus();
  const a=suTon(name);
  if(!a) return;
  try{a.currentTime=0;}catch(e){}
  const p=a.play();
  if(p&&p.catch) p.catch(()=>{});
}
function suD(g){
  if(g._su) return g._su;
  const d={typ:(g.dataset.mode==='digital')?'digital':'analog',
           runter:g.dataset.dir==='down',
           alarm:g.dataset.alarm==='1',
           alarmMs:+g.dataset.alarmms||0,
           startMs:+g.dataset.startms||0,
           sound:g.dataset.sound||'tone',
           msg:g.dataset.msg||'',
           wert:0, laeuft:false, t0:0, basis:0, ende:false, raf:0};
  d.wert = d.runter ? d.startMs : 0;
  g._su=d;
  return d;
}
function suWert(d){
  return d.laeuft
    ? (d.runter ? d.basis-(performance.now()-d.t0)
                : d.basis+(performance.now()-d.t0))
    : d.wert;
}
function suZiffern(g,ms){
  const zs=g.querySelectorAll('.su-ziff');
  if(!zs.length) return;
  let sek=Math.floor(Math.max(0,ms)/1000);
  let mm=Math.floor(sek/60), ss=sek%60;
  if(mm>99) mm=99;
  const txt=String(mm).padStart(2,'0')+String(ss).padStart(2,'0');
  zs.forEach((gz,i)=>{
    const z=txt.charAt(i);
    const an=SU_SEG[+z]||'';
    gz.querySelectorAll('.su-seg').forEach(s=>{
      s.style.opacity = an.indexOf(s.dataset.seg)>=0 ? 1 : 0;
    });
    // NO offset for the "1": a real seven-segment display leaves the
    // one on the right in its cell. An offset pushed it into the
    // neighbouring digit -- exactly why 10 and 12-19 were wrong
    gz.removeAttribute('transform');
  });
}
function suZeichnen(g,ms){
  const d=suD(g);
  const cx=+g.dataset.cx||156, cy=+g.dataset.cy||211;
  const w=Math.max(0,ms);
  if(d.typ==='digital'){
    suZiffern(g,w);
    return;
  }
  const sek=g.querySelector('.su-sek'), min=g.querySelector('.su-min');
  const s=(w/1000)%60;
  if(sek) sek.setAttribute('transform',
    'rotate('+(s*6).toFixed(3)+' '+cx+' '+cy+')');
  const mi=(w/60000)%30;
  const mcy=+g.dataset.mcy||cy;          // minute face sits above the centre
  if(min) min.setAttribute('transform',
    'rotate('+(mi*12).toFixed(3)+' '+cx+' '+mcy+')');
}
function suGesicht(g){
  const d=suD(g);
  const a=g.querySelector('.su-analog'), dig=g.querySelector('.su-digital');
  if(a) a.style.display = (d.typ==='analog')?'':'none';
  if(dig) dig.style.display = (d.typ==='digital')?'':'none';
  // analog: light dial, digital: dark -- the circles carry the
  // fill, so they are switched along.
  const hell=g.querySelector('circle.su-hell'), dunkel=g.querySelector('circle.su-dunkel');
  if(hell) hell.style.display = (d.typ==='analog')?'':'none';
  if(dunkel) dunkel.style.display = (d.typ==='digital')?'':'none';
}
function suMeldung(g,zeige){
  const f=g.querySelector('.su-meldwrap');
  if(f) f.style.display = zeige?'':'none';
  if(zeige){
    const t=g.querySelector('[data-su-msg]');
    const d=suD(g);
    if(t) t.textContent = d.msg || i18n('su_msgdef');
  }
}
function suTakt(g){
  const d=suD(g);
  if(!d.laeuft) return;
  let w=suWert(d);
  let ende=false;
  if(d.runter && w<=0){ w=0; ende=true; }
  else if(!d.runter && d.alarm && d.alarmMs>0 && w>=d.alarmMs){
    w=d.alarmMs; ende=true;
  }
  suZeichnen(g,w);
  if(ende){
    d.laeuft=false; d.wert=w; d.ende=true;
    suMeldung(g,true);
    suTonAn(d.sound);
    return;
  }
  d.raf=requestAnimationFrame(()=>suTakt(g));
}
function suStart(g){
  const d=suD(g);
  if(d.laeuft){                                   // Stopp
    d.wert=Math.max(0,suWert(d));
    d.laeuft=false;
    suZeichnen(g,d.wert);
    return;
  }
  if(d.ende){                                     // nach dem Alarm neu
    d.ende=false; suMeldung(g,false); suTonAus();
    d.wert = d.runter ? d.startMs : 0;
  }
  if(d.runter && d.wert<=0) d.wert=d.startMs;     // Timer: von vorn
  d.basis=d.wert; d.t0=performance.now(); d.laeuft=true;
  suZeichnen(g,d.wert);
  d.raf=requestAnimationFrame(()=>suTakt(g));
}
function suReset(g){
  const d=suD(g);
  d.laeuft=false; d.ende=false; d.wert = d.runter ? d.startMs : 0;
  suMeldung(g,false); suTonAus();
  suZeichnen(g,d.wert);
}
function suDlgFuellen(g){
  const d=suD(g);
  const box=g.querySelector('.su-dlgwrap');
  if(!box) return;
  const typ=box.querySelector('[data-su-feld="typ"]');
  if(typ) typ.value=d.typ;
  box.querySelectorAll('[data-su-feld="dir"]').forEach(r=>{
    r.checked = (r.value===(d.runter?'down':'up'));
  });
  const al=box.querySelector('[data-su-feld="alarm"]');
  if(al) al.checked=d.alarm;
  const mi=box.querySelector('[data-su-feld="min"]');
  const se=box.querySelector('[data-su-feld="sek"]');
  if(mi) mi.value=Math.floor(d.alarmMs/60000);
  if(se) se.value=Math.floor(d.alarmMs/1000)%60;
  const so=box.querySelector('[data-su-feld="sound"]');
  if(so) so.value=d.sound;
  const ms=box.querySelector('[data-su-feld="msg"]');
  if(ms) ms.value=d.msg;
}
function suDlg(g,zeige){
  const box=g.querySelector('.su-dlgwrap');
  if(!box) return;
  if(zeige) suDlgFuellen(g);
  box.style.display = zeige?'':'none';
}
function suDlgOk(g){
  const box=g.querySelector('.su-dlgwrap');
  if(!box) return;
  const d=suD(g);
  const typ=box.querySelector('[data-su-feld="typ"]');
  if(typ) d.typ = (typ.value==='digital')?'digital':'analog';
  const r=[...box.querySelectorAll('[data-su-feld="dir"]')].find(x=>x.checked);
  if(r) d.runter = (r.value==='down');
  const al=box.querySelector('[data-su-feld="alarm"]');
  if(al) d.alarm=al.checked;
  const mi=parseInt((box.querySelector('[data-su-feld="min"]')||{}).value,10);
  const se=parseInt((box.querySelector('[data-su-feld="sek"]')||{}).value,10);
  let mins=isNaN(mi)?0:Math.max(0,Math.min(999,mi));
  let seks=isNaN(se)?0:Math.max(0,Math.min(59,se));
  d.alarmMs=(mins*60+seks)*1000;
  d.startMs=d.alarmMs;          // the starting value while counting down
  const so=box.querySelector('[data-su-feld="sound"]');
  if(so) d.sound=so.value||'none';
  const ms=box.querySelector('[data-su-feld="msg"]');
  if(ms) d.msg=ms.value;
  // The clock adapts to the new settings: when counting down
  // the set time applies, when counting up 0.
  d.laeuft=false; d.ende=false;
  d.wert = d.runter ? d.alarmMs : 0;
  suMeldung(g,false); suTonAus(); suGesicht(g);
  suDlg(g,false);
  suZeichnen(g,d.wert);
}
function suInit(g){
  suD(g);
  suGesicht(g);
  suZeichnen(g,suD(g).wert);
  g.addEventListener('click',ev=>{
    const b=ev.target.closest && ev.target.closest('[data-su-cmd]');
    if(!b) return;
    ev.stopPropagation();
    const k=b.dataset.suCmd;
    if(k==='start') suStart(g);
    else if(k==='reset') suReset(g);
    else if(k==='settings') suDlg(g,true);
    else if(k==='cancel') suDlg(g,false);
    else if(k==='ok') suDlgOk(g);
    else if(k==='close'){ suMeldung(g,false); suTonAus(); }
    else if(k==='play'){
      const box=g.querySelector('.su-dlgwrap');
      const so=box&&box.querySelector('[data-su-feld="sound"]');
      suTonAn(so?so.value:suD(g).sound);
      setTimeout(suTonAus,1400);
    }
  });
}
document.querySelectorAll('g[data-su]').forEach(g=>suInit(g));

// ---------------------------------------------- Uhr (Clock.swf)
// REAL clock: shows the system time, on request in another time zone.
// The time zones are FIXED GMT offsets -- exactly like the list in the
// template (no daylight saving, otherwise "(GMT+2:00) Athens" would be a lie).
// Analog: drei Zeiger; digital: sechs Sieben-Segment-Ziffern (12/24 h).
// chime on the full hour if one is chosen in the dialog.
const CL_AUDIO={};
function clTon(name){
  if(!name || name==='none') return;
  if(!CL_AUDIO[name]){
    const el=document.querySelector('script[data-suton="'+name+'"]');
    if(!el) return;
    const a=new Audio('data:audio/wav;base64,'+el.textContent.trim());
    a.loop=false; a.volume=0.9;          // hour chime: ONCE, not in a loop
    CL_AUDIO[name]=a;
  }
  const a=CL_AUDIO[name];
  try{a.currentTime=0;}catch(e){}
  const p=a.play();
  if(p&&p.catch) p.catch(()=>{});
}
function clD(g){
  if(g._cl) return g._cl;
  const m=g.dataset.mode||'analog';
  const d={typ:(m==='digital12'||m==='digital24')?m:'analog',
           zone:+g.dataset.zone, chime:g.dataset.chime||'none',
           letzterTon:''};
  if(isNaN(d.zone)) d.zone=-1;
  g._cl=d;
  return d;
}
// time zone -1 = local time of the machine, otherwise a fixed GMT offset in minutes.
// ATTENTION: ONLY -1 is local time -- the western zones are negative themselves
// (GMT-12 = -720 ... GMT-1 = -60). "zone >= 0" stood here before, so
// all western zones silently showed local time (found while
// measuring: choosing GMT-12 left the preview at 107 degrees).
function clZeit(zone){
  const now=new Date();
  if(zone === -1 || zone === null || zone === undefined || isNaN(zone))
    return {h:now.getHours(),m:now.getMinutes(),s:now.getSeconds()};
  const t=new Date(now.getTime()+zone*60000);
  return {h:t.getUTCHours(),m:t.getUTCMinutes(),s:t.getUTCSeconds()};
}
function clZiffern(g,z,zwoelf){
  const zs=g.querySelectorAll('.cl-digital .su-ziff');
  if(!zs.length) return;
  let hh = zwoelf ? String(z.h%12||12) : String(z.h).padStart(2,'0');
  if(zwoelf) hh = (hh.length<2?' ':'')+hh;      // 12-Stunden: ohne Null vorn
  const txt=hh+String(z.m).padStart(2,'0')+String(z.s).padStart(2,'0');
  zs.forEach((gz,i)=>{
    const an=SU_SEG[parseInt(txt.charAt(i),10)]||'';
    gz.querySelectorAll('.su-seg').forEach(s=>{
      s.style.opacity = an.indexOf(s.dataset.seg)>=0 ? 1 : 0;
    });
    gz.removeAttribute('transform');
  });
}
function clZeichnen(g,z,typ){
  const cx=+g.dataset.cx||180, cy=+g.dataset.cy||215.5;
  const dig = typ!=='analog';
  const setz=(sel,an)=>{const e=g.querySelector(sel); if(e) e.style.display=an?'':'none';};
  setz('.cl-analog',!dig); setz('.cl-sek',!dig); setz('.cl-digital',dig);
  setz('.cl-hell',!dig); setz('.cl-dunkel',dig);
  if(dig){
    clZiffern(g,z,typ==='digital12');
    // AM/PM marker only with 12 hours
    const apm=g.querySelector('.cl-ampm');
    if(apm){
      apm.style.display = (typ==='digital12')?'':'none';
      apm.textContent = (z.h<12)?'AM':'PM';
    }
    return;
  }
  const dreh=(sel,deg)=>{const e=g.querySelector(sel);
    if(e) e.setAttribute('transform','rotate('+deg.toFixed(3)+' '+cx+' '+cy+')');};
  dreh('.cl-std',(z.h%12)*30+z.m*0.5);
  dreh('.cl-min',z.m*6+z.s*0.1);
  dreh('.cl-sek',z.s*6);
}
// preview in the dialog: follows the CHOICE of time zone AND clock type -- analog
// shows hands, 12/24 h shows the digital plate.
function clVorschau(g,z,typ){
  const box=g.querySelector('.cl-dlgwrap');
  if(!box) return;
  const dig = (typ==='digital12' || typ==='digital24');
  const ana = box.querySelector('.cl-pv'), di = box.querySelector('.cl-pv-dig');
  if(ana) ana.style.display = dig?'none':'';
  if(di) di.style.display = dig?'':'none';
  if(dig){
    const hh = (typ==='digital12') ? String(z.h%12||12)
                                   : String(z.h).padStart(2,'0');
    const t = box.querySelector('.cl-pv-zeit');
    if(t) t.textContent = hh + ':' + String(z.m).padStart(2,'0') + ':'
                             + String(z.s).padStart(2,'0');
    const a = box.querySelector('.cl-pv-apm');
    if(a) a.textContent = (typ==='digital12') ? (z.h<12?'AM':'PM') : '';
    return;
  }
  const dreh=(sel,deg)=>{const e=box.querySelector(sel);
    if(e) e.style.transform='rotate('+deg.toFixed(2)+'deg)';};
  dreh('.cl-pv-std',(z.h%12)*30+z.m*0.5);
  dreh('.cl-pv-min',z.m*6+z.s*0.1);
  dreh('.cl-pv-sek',z.s*6);
}
function clTick(g){
  const d=clD(g);
  const z=clZeit(d.zone);
  clZeichnen(g,z,d.typ);
  const box=g.querySelector('.cl-dlgwrap');
  if(box && box.style.display!=='none'){
    const zs=box.querySelector('[data-cl-feld="zone"]');
    const ts=box.querySelector('[data-cl-feld="typ"]');
    clVorschau(g, clZeit(zs?parseInt(zs.value,10):d.zone),
               ts?ts.value:d.typ);
  }
  // chime on the full hour -- once per hour, not continuously
  if(d.chime!=='none' && z.m===0 && z.s===0){
    const schluessel=new Date().toDateString()+'|'+z.h+'|'+d.zone;
    if(d.letzterTon!==schluessel){ d.letzterTon=schluessel; clTon(d.chime); }
  }
}
function clDlgFuellen(g){
  const d=clD(g), box=g.querySelector('.cl-dlgwrap');
  if(!box) return;
  const f=n=>box.querySelector('[data-cl-feld="'+n+'"]');
  if(f('typ')) f('typ').value=d.typ;
  if(f('chime')) f('chime').value=d.chime;
  if(f('zone')) f('zone').value=String(d.zone);
}
function clDlg(g,zeige){
  const box=g.querySelector('.cl-dlgwrap');
  if(!box) return;
  if(zeige) clDlgFuellen(g);
  box.style.display = zeige?'':'none';
}
function clDlgOk(g){
  const d=clD(g), box=g.querySelector('.cl-dlgwrap');
  if(!box) return;
  const f=n=>box.querySelector('[data-cl-feld="'+n+'"]');
  if(f('typ')) d.typ=f('typ').value||'analog';
  if(f('chime')) d.chime=f('chime').value||'none';
  if(f('zone')) d.zone=parseInt(f('zone').value,10);
  if(isNaN(d.zone)) d.zone=-1;
  g.dataset.mode=d.typ; g.dataset.zone=d.zone; g.dataset.chime=d.chime;
  clDlg(g,false);
  clTick(g);
}
function clInit(g){
  const d=clD(g);
  // time zone label in the browser language (the German version stands
  // in the source; fr/es take the English place names).
  g.querySelectorAll('[data-tz-de]').forEach(o=>{
    const t=o.getAttribute('data-tz-'+uiSprache)||o.getAttribute('data-tz-en');
    if(t) o.textContent=t;
  });
  // select fields take effect IMMEDIATELY: preview and clock type do not hang
  // on the 200 ms tick -- on slow machines a change otherwise looked as if
  // nothing happened.
  g.querySelectorAll('[data-cl-feld]').forEach(f=>{
    f.addEventListener('change', ()=>clTick(g));
    f.addEventListener('input', ()=>clTick(g));
  });
  g.addEventListener('click',ev=>{
    const b=ev.target.closest && ev.target.closest('[data-cl-cmd]');
    if(!b) return;
    ev.stopPropagation();
    const k=b.dataset.clCmd;
    if(k==='settings') clDlg(g,true);
    else if(k==='cancel') clDlg(g,false);
    else if(k==='ok') clDlgOk(g);
    else if(k==='play'){
      const box=g.querySelector('.cl-dlgwrap');
      const sel=box&&box.querySelector('[data-cl-feld="chime"]');
      clTon(sel?sel.value:d.chime);
    }
  });
  clTick(g);
  setInterval(()=>clTick(g),200);
}
document.querySelectorAll('g[data-cl]').forEach(g=>clInit(g));

// ------------------------------------------------------ Lehruhr (JudyClock)
// display = stored angles (compatibility, even nonsense pairs).
// FROM THE FIRST DRAG coupled like a real clock:
// the hour hand follows the minute hand; when dragging the
// hour hand the minute hand follows 12x. Stop at 0..720 minutes.
//
// internal value is the MINUTE SUM t: minute hand = (t%60)*6 degrees,
// hour hand = t*0.5 degrees. A drag is computed as an ANGLE DIFFERENCE to the handle
// (not as an absolute angle) -- otherwise the clock jumps as soon as the
// finger moves past 12.
function lmD(g){
  if(!g._lm)
    g._lm={min:+g.dataset.min||0, std:+g.dataset.std||0,
           dial:g.dataset.dial==='1', zug:null};
  return g._lm;
}
function lmInnen(g){ return g.querySelector('.lm-innen'); }
// angle of the finger about the case centre: 0 = 12 o'clock, positive values
// clockwise. Measured in the coordinate system of the drawing (the box
// scaling is divided out via the CTM).
function lmWinkel(g, evt){
  const el=lmInnen(g), svg=g.ownerSVGElement;
  // Convert the CENTRE into screen space first: `data-cx/cy` are
  // units of the DRAWING, the finger arrives in screen px. Before,
  // the finger was converted back into the drawing -- which ignored the
  // offset of the object group (widget box), and the
  // angle was too small by a factor of ~11.
  const p=svg.createSVGPoint();
  p.x=+g.dataset.cx; p.y=+g.dataset.cy;
  const c=p.matrixTransform(el.getScreenCTM());
  return Math.atan2(evt.clientX-c.x, c.y-evt.clientY)*180/Math.PI;
}
function lmZeichnen(g){
  const d=lmD(g), cx=+g.dataset.cx, cy=+g.dataset.cy;
  const dreh=(sel,deg)=>{const e=g.querySelector(sel);
    if(e) e.setAttribute('transform','rotate('+deg.toFixed(2)+' '+cx+' '+cy+')');};
  dreh('.lm-min',d.min); dreh('.lm-std',d.std);
  g.dataset.min=d.min.toFixed(2); g.dataset.std=d.std.toFixed(2);
  g.dataset.dial=d.dial?'1':'0';
  const bl=g.querySelector('.lm-dial'); if(bl) bl.style.display=d.dial?'':'none';
  g.querySelectorAll('.lm-ic-an').forEach(e=>e.style.display=d.dial?'':'none');
  g.querySelectorAll('.lm-ic-aus').forEach(e=>e.style.display=d.dial?'none':'');
  const ti=g.querySelector('.lm-knopf title');
  if(ti) ti.textContent=i18n(d.dial?'lm_verbergen':'lm_zeigen');
}
// set the minute position, draw the hands coupled. The 12 hours run
// THROUGH: no stop at 0/720 (the hour hand
// cannot cross the 12 left or right, one
// must always interrupt the rotation first"). The stop I had
// not proven -- dropped entirely.
function lmStellen(g,t){
  const d=lmD(g);
  const m=((t%60)+60)%60, s=((t%720)+720)%720;   // negatives t mitrechnen
  d.min=(m*6)%360;
  d.std=(s*0.5)%360;
  lmZeichnen(g);
}
function lmGriff(g,evt,hand){
  const d=lmD(g);
  // start value from what stands on the dial: the hour from the
  // hour hand, the minutes from the minute hand. With a nonsense
  // pair from the file the hour hand snaps on first touch
  // (agreed: faithful display, coupled operation).
  const t = (hand==='min')
      ? 60*Math.floor(((d.std%360)+1e-6)/30) + (d.min%360)/6
      : 2*(d.std%360);
  d.zug={hand:hand, aLast:lmWinkel(g,evt), t:t};
  g.classList.add('lm-zieht');
}
function lmBewegen(g,evt){
  const d=lmD(g), z=d.zug;
  if(!z) return;
  // compute STEP BY STEP: difference to the LAST frame (normalised
  // to -180..180) and sum up. Before, the difference to the HAND stood here --
  // which jumps by 360 degrees as soon as the finger is more than 180 degrees from the handle
  // is removed (the hour hand jumps on a
  // certain point"): measured in the video at 195 degrees after touching
  // hour hand 318.25 -> 289.50, and when dragging the hour hand the
  // minute hand dropped out at the same spot.
  const a=lmWinkel(g,evt);
  let step=a-z.aLast;
  while(step>180) step-=360;
  while(step<-180) step+=360;
  z.aLast=a;
  // one turn of the minute hand = 60 minutes, of the hour hand = 720.
  // do NOT clamp: the 12 is crossed in one drag (see lmStellen).
  z.t += step*(z.hand==='min' ? 60/360 : 720/360);
  lmStellen(g,z.t);
}
function lmDialogSchalten(g){
  const d=lmD(g); d.dial=!d.dial; lmZeichnen(g);
}
function lmInit(g){
  g.addEventListener('pointerdown',ev=>{
    const griff=ev.target.closest && ev.target.closest('[data-lm-griff]');
    const knopf=ev.target.closest && ev.target.closest('[data-lm-cmd]');
    if(!griff && !knopf) return;   // otherwise the widget stays draggable
    ev.stopPropagation();
    if(!griff) return;             // Knopf: Klick kommt beim Loslassen
    ev.preventDefault();
    lmGriff(g,ev,griff.dataset.lmGriff);
    try{ g.setPointerCapture(ev.pointerId); }catch(e){}
  });
  g.addEventListener('pointermove',ev=>{
    const d=lmD(g);
    if(!d.zug) return;
    ev.preventDefault(); ev.stopPropagation();
    lmBewegen(g,ev);
  });
  const ende=ev=>{
    const d=lmD(g);
    if(!d.zug) return;
    d.zug=null; g.classList.remove('lm-zieht');
    try{ g.releasePointerCapture(ev.pointerId); }catch(e){}
  };
  g.addEventListener('pointerup',ende);
  g.addEventListener('pointercancel',ende);
  g.addEventListener('click',ev=>{
    if(!(ev.target.closest && ev.target.closest('[data-lm-cmd="dial"]'))) return;
    ev.stopPropagation();
    lmDialogSchalten(g);
  });
  g.addEventListener('keydown',ev=>{
    if(ev.key!==' ' && ev.key!=='Enter') return;
    if(!(ev.target.closest && ev.target.closest('[data-lm-cmd="dial"]'))) return;
    ev.preventDefault(); ev.stopPropagation();
    lmDialogSchalten(g);
  });
  lmZeichnen(g);
}
document.querySelectorAll('g[data-lm]').forEach(g=>lmInit(g));

// ------------------------------------------------------ dice cup
// state: die1..die4 (values) and numDice (1..4), see _wuerfel in the converter.
// A click on the cup re-rolls ALL lying dice; `+` adds a die, `-` removes one
// (1..4); the gear opens the settings.
// After every throw the values stand in data-w1..data-w4 and the position in
// the transform attribute -- all readable in the test.
const DI_TYPEN=['zahlen6','brueche','symbole','zahlen10'];   // Index = diceType
const DI_AUGEN={1:[2],2:[0,6],3:[0,2,6],4:[0,1,5,6],5:[0,1,2,5,6],
                6:[0,1,3,4,5,6]};
const DI_SPANNE={zahlen6:6,zahlen10:10,brueche:6,symbole:4};
function diD(g){
  if(!g._di)
    g._di={typ:g.dataset.typ||'zahlen6', n:+g.dataset.n||1,
           anim:g.dataset.anim==='1',
           w:[+g.dataset.w1||1, +g.dataset.w2||1, +g.dataset.w3||1,
              +g.dataset.w4||1],
           zeichen:{de:(g.dataset.zeichenDe||'').split(';'),
                    en:(g.dataset.zeichenEn||'').split(';'),
                    fr:(g.dataset.zeichenFr||'').split(';'),
                    es:(g.dataset.zeichenEs||'').split(';')},
           laeuft:false};
  return g._di;
}
// operators of the BROWSER language; unknown languages get English
// (operators by language version ... and for non-
// operators of the BROWSER language; unknown languages get English.
function diZeichen(d, wert){
  const satz=d.zeichen[uiSprache]||d.zeichen.en;
  return satz[wert]||'';
}
function diWert(typ, roh){
  if(typ==='zahlen6'||typ==='brueche') return Math.max(1,Math.min(6,roh||1));
  if(typ==='zahlen10') return ((roh%10)+10)%10;
  return ((roh%4)+4)%4;
}

// ---------- d10: five-sided trapezohedron ---------------------------------
// ten kite faces, five above and five below, equator as a tooth ring.
// The numbers follow the usual d10 rule "opposite faces
// add up to 9"; the front face carries the rolled value.
// The digits are PATHS (no font) so the 7 in the German area carries the
// crossbar and not otherwise.
const DI_ZIFFERN={
 '0':'M50,12 C29,12 23,33 23,50 C23,67 29,88 50,88 C71,88 77,67 77,50 C77,33 71,12 50,12 Z',
 '1':'M42,28 L58,13 L58,88',
 '2':'M24,30 C24,8 76,8 76,30 C76,47 49,61 24,88 L78,88',
 '3':'M24,24 C24,6 76,6 76,26 C76,43 58,49 52,50 C70,52 78,59 78,72 C78,92 24,92 24,70',
 '4':'M62,10 L22,62 L80,62 M62,14 L62,90',
 '5':'M74,10 L34,10 L30,46 C44,40 78,44 78,68 C78,92 30,92 24,72',
 '6':'M70,10 C40,14 24,40 24,66 C24,88 76,88 76,66 C76,44 44,42 26,62',
 '7':'M22,10 L78,10 L44,90',
 '8':'M50,50 C30,50 26,10 50,10 C74,10 70,50 50,50 C28,50 24,90 50,90 C76,90 72,50 50,50',
 '9':'M30,90 C60,86 76,60 76,34 C76,12 24,12 24,34 C24,56 56,58 74,38'};
const DI_QUER='M31,52 L67,52';          // deutsche 7: mittiger Querbalken
const DI_NS='http://www.w3.org/2000/svg';
function diKnoten(tag, attrs){
  const e=document.createElementNS(DI_NS, tag);
  for(const k in attrs) e.setAttribute(k, attrs[k]);
  return e;
}
// a digit as a stroke path, height h, centre (cx, cy), rotated by `winkel`
// degrees (the number stands upright on its face, as in the original).
function diZiffer(box, z, cx, cy, h, winkel){
  const s=h/78.0;
  const g=diKnoten('g',{transform:'translate('+cx.toFixed(2)+' '
    +cy.toFixed(2)+') rotate('+(winkel||0).toFixed(1)+') scale('
    +s.toFixed(4)+') translate(-50,-50)'});
  g.appendChild(diKnoten('path',{d:DI_ZIFFERN[String(z)]||'', fill:'none',
    stroke:'#FFFFFF', 'stroke-width':15, 'stroke-linecap':'round',
    'stroke-linejoin':'round'}));
  if(String(z)==='7' && uiSprache==='de')
    g.appendChild(diKnoten('path',{d:DI_QUER, fill:'none', stroke:'#FFFFFF',
      'stroke-width':15, 'stroke-linecap':'round'}));
  box.appendChild(g);
}
function diFlaechePkt(p){
  let a=0;
  for(let i=0;i<p.length;i++){
    const q=p[(i+1)%p.length];
    a+=p[i][0]*q[1]-q[0]*p[i][1];
  }
  return Math.abs(a)/2;
}
function diPolyZeichnen(box, wert, uid){
  if(!box) return;
  while(box.firstChild) box.removeChild(box.firstChild);
  const R=66, D=0.26, H=0.88, TILT=20*Math.PI/180;
  const eq=[];
  for(let k=0;k<10;k++){
    const a=(-90+k*36)*Math.PI/180;
    // ring in the x-z plane, teeth towards +-y -- the POLES lie on the
    // vertical axis. (The first version had them on the viewing axis: then one looks
    // into the body from above and the front face is none.)
    eq.push([Math.cos(a), (k%2===0?D:-D), Math.sin(a)]);
  }
  const T=[0,H,0], B=[0,-H,0];
  const cs=Math.cos(TILT), sn=Math.sin(TILT);
  const pr=p=>{                        // tilt around X and project
    const y=p[1]*cs-p[2]*sn, z=p[1]*sn+p[2]*cs;
    return [p[0]*R, -y*R, z];
  };
  const flaechen=[];
  for(let i=0;i<5;i++){
    // tip first: it gives the up direction of the number on the face
    flaechen.push({key:'o'+i, oben:true,
      pk:[T, eq[(2*i)%10], eq[(2*i+1)%10], eq[(2*i+2)%10]]});
    flaechen.push({key:'u'+i, oben:false,
      pk:[B, eq[(2*i+1)%10], eq[(2*i+2)%10], eq[(2*i+3)%10]]});
  }
  // rotate the 3D points along: that gives the face normal for the lighting
  const dreh=p=>{ const y=p[1]*cs-p[2]*sn, z=p[1]*sn+p[2]*cs;
                  return [p[0], y, z]; };
  const geoms=flaechen.map(f=>{
    const pts=f.pk.map(pr);
    const p3=f.pk.map(dreh);
    const u=[p3[1][0]-p3[0][0], p3[1][1]-p3[0][1], p3[1][2]-p3[0][2]];
    const v=[p3[2][0]-p3[0][0], p3[2][1]-p3[0][1], p3[2][2]-p3[0][2]];
    let n=[u[1]*v[2]-u[2]*v[1], u[2]*v[0]-u[0]*v[2], u[0]*v[1]-u[1]*v[0]];
    const ln=Math.hypot(n[0],n[1],n[2])||1;
    n=[n[0]/ln, n[1]/ln, n[2]/ln];
    return {key:f.key, pts:pts, spitze:pts[0], nz:Math.abs(n[2]),
            z:pts.reduce((s,p)=>s+p[2],0)/pts.length};
  });
  // distribute the numbers: front the value, opposite 9-value, the four remaining
  // face pairs get the rest (pairs summing to 9).
  let vorn=geoms[0];
  geoms.forEach(gm=>{ if(gm.z>vorn.z) vorn=gm; });
  const iP=(vorn.key.charAt(0)==='o')
    ? +vorn.key.slice(1) : ((+vorn.key.slice(1)-2+5)%5);
  const zahl={};
  const obenKey='o'+iP, untenKey='u'+((iP+2)%5);
    // front face = rolled value, opposite = 9 minus value
  if(vorn.key===obenKey){ zahl[obenKey]=wert; zahl[untenKey]=(9-wert+10)%10; }
  else { zahl[untenKey]=wert; zahl[obenKey]=(9-wert+10)%10; }
  const paare=[[0,9],[1,8],[2,7],[3,6],[4,5]];
  const frei=[];
  for(const pa of paare){ if(pa.indexOf(wert)<0) frei.push(pa[0]); }
  let fi=0;
  for(let i=0;i<5;i++){
    if(i===iP) continue;
    const a=frei[fi++];
    zahl['o'+i]=a;
    zahl['u'+((i+2)%5)]=(9-a)%10;
  }
  // If the front face lies in the LOWER half, its number stands on its head
  // (its up direction points to the lower pole). Then the whole projection is
  // rotated by 180 degrees -- a rotation of the body about the viewing axis.
  if(vorn.key.charAt(0)==='u') box.setAttribute('transform','rotate(180)');
  else box.removeAttribute('transform');
  geoms.sort((a,b)=>a.z-b.z);           // hinten zuerst zeichnen
  // lighting by face normal: the face turned towards the viewer
  // is brightest (the values must stay readable), the tilting
  // faces get darker.
  geoms.forEach(gm=>{
    const t=gm.nz;
    const farbe=(t>0.85)?'#F9AE79':((t>0.62)?'#EE8850':((t>0.40)?'#D96A38':'#B4451B'));
    box.appendChild(diKnoten('path',{
      d:'M'+gm.pts.map(p=>p[0].toFixed(1)+','+p[1].toFixed(1)).join(' L')+' Z',
      fill:farbe, stroke:'#8C3A18', 'stroke-width':0.7,
      'stroke-opacity':0.5}));
  });
  geoms.forEach(gm=>{
    if(gm.z<0.15) return;               // only the ones facing the viewer
    const fl=diFlaechePkt(gm.pts);
    if(fl<350) return;
    let cx=0, cy=0;
    gm.pts.forEach(p=>{ cx+=p[0]/gm.pts.length; cy+=p[1]/gm.pts.length; });
    // up direction: from the face centre to the tip (pole) -- this way the
    // number stands upright on its kite face.
    const ux=gm.spitze[0]-cx, uy=gm.spitze[1]-cy;
    const winkel=Math.atan2(ux, -uy)*180/Math.PI;
    const vorn=(gm===geoms[geoms.length-1]);
    const h=vorn ? Math.min(40, 0.8*Math.sqrt(fl))
                 : Math.min(20, 0.45*Math.sqrt(fl));
    diZiffer(box, zahl[gm.key], cx, cy, h, winkel);
  });
}

// One throw: equal probability for EVERY character of the kind:
// "for our dice the probability for each operator should be
// equal anyway") -- hence no weighted catalogue.
function diZufall(typ){
  const m=DI_SPANNE[typ]||6;
  return (typ==='zahlen10'||typ==='symbole')
    ? Math.floor(Math.random()*m) : 1+Math.floor(Math.random()*m);
}
// pip positions per value -- the 6 has a larger row spacing, otherwise
// the pips touch. Six pips are in the SVG, position and
// visibility is set by this function.
const DI_AUGEN_POS={1:[[0,0]],
  2:[[-24.8,-24.8],[24.8,24.8]],
  3:[[-24.8,-24.8],[0,0],[24.8,24.8]],
  4:[[-24.8,-24.8],[24.8,-24.8],[-24.8,24.8],[24.8,24.8]],
  5:[[-24.8,-24.8],[24.8,-24.8],[0,0],[-24.8,24.8],[24.8,24.8]],
  6:[[-24.8,-35],[24.8,-35],[-24.8,0],[24.8,0],[-24.8,35],[24.8,35]]};
function diAugen(el, wert){
  const p=el.querySelector('.di-pips');
  if(!p) return;
  p.style.display='';
  const lagen=DI_AUGEN_POS[Math.max(1,Math.min(6,wert))]||[[0,0]];
  p.querySelectorAll('.di-auge').forEach((a,i)=>{
    const l=lagen[i];
    if(l){ a.style.display=''; a.setAttribute('cx',l[0]); a.setAttribute('cy',l[1]); }
    else { a.style.display='none'; }
  });
}
// draw the content of ONE die (value, colour, visibility of the contents).
// The POSITION (transform) is not touched here.
function diInhalt(el, typ, wert, d, uid){
  el.dataset.wert=wert;
  const poly=(typ==='zahlen10');
  const koerper=el.querySelector('.di-koerper');
  const seite=el.querySelector('.di-seite');
  const pg=el.querySelector('.di-poly');
  if(koerper){
    koerper.style.display=poly?'none':'';
    koerper.setAttribute('fill','url(#di_'+typ+'_'+uid+')');
  }
  if(seite){
    seite.style.display=poly?'none':'';
    seite.setAttribute('fill','url(#di_seite_'+typ+'_'+uid+')');
  }
  if(pg) pg.style.display=poly?'':'none';
  el.querySelectorAll('.di-pips,.di-zahl,.di-bruch,.di-sym')
    .forEach(b=>{ b.style.display='none'; });
  if(typ==='zahlen6'){
    diAugen(el, wert);
  } else if(typ==='zahlen10'){
    // The body (trapezohedron) carries the number itself; the <text> stays out.
    diPolyZeichnen(el.querySelector('.di-poly'), wert, uid);
  } else if(typ==='brueche'){
    const b=el.querySelector('.di-bruch');
    if(b){
      b.style.display='';
      const n=b.querySelector('.di-bn');
      if(n) n.textContent=String(wert);
    }
  } else {
    const grp=el.querySelector('.di-sym');
    if(grp){
      grp.style.display='';
      const z=diZeichen(d, wert);
      const t=grp.querySelector('.di-symt');
      const p1=grp.querySelector('[data-pk="1"]');
      const p2=grp.querySelector('[data-pk="2"]');
      // middle dot and colon as DOTS: as font they are tiny.
      const punkt=(z==='\u00b7'||z===':');
      if(t){ t.textContent=punkt?'':z; }
      if(p1&&p2){
        p1.style.display=punkt?'':'none';
        p2.style.display=(z===':')?'':'none';
        p1.setAttribute('cy', z===':'?'-15':'0');
      }
    }
  }
}
// slot table per count: groups separated by ';', dice by '|', each die 'x,y'
// (comes from the converter, data-plaetze).
function diPlaetze(g, n){
  const t=(g.dataset.plaetze||'').split(';')[n-1]||'';
  return t.split('|').filter(Boolean).map(s=>s.split(',').map(Number));
}
// Place all dice on the slots of the CURRENT count (without a throw). Without
// that, switching from 2 to 4 dice left two standing on the 2-slot
// and overlapping (noticed in the render).
function diLegen(g){
  const d=diD(g), pl=diPlaetze(g, d.n);
  g.querySelectorAll('.di-w').forEach((el,i)=>{
    const p=pl[i];
    if(!p) return;
    const dr=+el.dataset.dreh||0;
    el.dataset.x0=p[0]; el.dataset.y0=p[1];
    el.setAttribute('transform','translate('+p[0].toFixed(2)+' '
      +p[1].toFixed(2)+') rotate('+dr.toFixed(1)+')');
  });
}
// draw all dice: count, values, colour of the cup. The POSITION stays
// untouched (it comes from the converter and, on a throw, from diWurf).
function diZeichnen(g){
  const d=diD(g), uid=g.dataset.uid||'';
  // cup carries the colour of its kind (green/blue/violet/orange)
  const ring=g.querySelector('.di-ring');
  if(ring) ring.setAttribute('fill','url(#di_ring_'+d.typ+'_'+uid+')');
  const wand=g.querySelector('.di-innen');
  if(wand) wand.setAttribute('fill','url(#di_innen_'+d.typ+'_'+uid+')');
  g.querySelectorAll('.di-w').forEach((el,i)=>{
    const sicht=(i<d.n);
    el.style.display=sicht?'':'none';
    if(sicht) diInhalt(el, d.typ, diWert(d.typ, d.w[i]), d, uid);
  });
  g.dataset.typ=d.typ;
  g.dataset.n=d.n;
  g.dataset.w1=d.w[0]; g.dataset.w2=d.w[1];
  g.dataset.w3=d.w[2]; g.dataset.w4=d.w[3];
}
// write the end position: [x, y, rotation] per die.
function diSetzen(g, lage){
  g.querySelectorAll('.di-w').forEach((el,i)=>{
    const l=lage[i];
    if(!l) return;
    el.setAttribute('transform','translate('+l[0].toFixed(2)+' '
      +l[1].toFixed(2)+') rotate('+l[2].toFixed(1)+')');
  });
}
// One throw: result and final position are fixed IMMEDIATELY (data-w1..4, transform) --
// the eight steps after that only show the way there (wobbling values and
// positions), at the end the result is restored. This way the throw is
// testable without waiting.
function diWurf(g){
  const d=diD(g);
  if(d.laeuft) return;
  const ziel=[], lage=[], pl=diPlaetze(g, d.n), nWurf=d.n;
  for(let i=0;i<4;i++){
    ziel.push(diZufall(d.typ));
    const p=pl[i]||[272, 250];       // Notnagel: Bechermitte
    lage.push([p[0]+(Math.random()*2-1)*12, p[1]+(Math.random()*2-1)*12,
               (Math.random()*2-1)*40]);
  }
  d.w=ziel.slice();
  diSetzen(g, lage);
  diZeichnen(g);
  d.laeuft=true;
  let k=0;
  const N=8;
  const tick=()=>{
    k++;
    if(k>=N){
      // If the count was changed during the animation, the
      // remembered positions belong to the old count -> then lay out fresh.
      if(d.n===nWurf) diSetzen(g, lage); else diLegen(g);
      diZeichnen(g); d.laeuft=false; return;
    }
    g.querySelectorAll('.di-w').forEach((el,i)=>{
      if(i>=d.n) return;
      const x0=+el.dataset.x0||0, y0=+el.dataset.y0||0;
      const x=x0+(Math.random()*2-1)*26, y=y0+(Math.random()*2-1)*20;
      el.setAttribute('transform','translate('+x.toFixed(2)+' '
        +y.toFixed(2)+') rotate('+((Math.random()*2-1)*70).toFixed(1)+')');
      diInhalt(el, d.typ, diZufall(d.typ), d, g.dataset.uid||'');
    });
    setTimeout(tick,60);
  };
  setTimeout(tick,20);
}
// + and -: change the count. The extra die shows the value that stands in
// the file (the file holds all four values); rolling only happens
// on a click on the cup.
function diAnzahl(g, delta){
  const d=diD(g);
  const alt=d.n;
  d.n=Math.max(1,Math.min(4, d.n+delta));
  if(d.n===alt) return;
  diLegen(g);          // jeder Wuerfel auf seinen Platz fuer diese Anzahl
  diZeichnen(g);
}
function diDlg(g, an){
  const w=g.querySelector('.di-dlgwrap');
  if(!w) return;
  w.style.display=an?'':'none';
  if(!an) return;
  const d=diD(g);
  const pv=g.querySelector('.di-pv');
  if(pv) pv.dataset.typ=d.typ;
  g.querySelectorAll('[data-di-typ]').forEach(r=>{
    r.checked=(+r.dataset.diTyp===DI_TYPEN.indexOf(d.typ));
  });
}
function diDlgOk(g){
  const d=diD(g);
  const r=g.querySelector('[data-di-typ]:checked');
  if(r){
    const t=DI_TYPEN[+r.dataset.diTyp];
    if(t) d.typ=t;
  }
  diDlg(g,false);
  diZeichnen(g);
}
function diInit(g){
  const d=diD(g);
  // preview follows the choice in the dialog IMMEDIATELY (as with the clock).
  g.addEventListener('change',ev=>{
    const r=ev.target.closest && ev.target.closest('[data-di-typ]');
    if(!r) return;
    const pv=g.querySelector('.di-pv');
    const t=DI_TYPEN[+r.dataset.diTyp];
    if(pv && t) pv.dataset.typ=t;
  });
  g.addEventListener('click',ev=>{
    const b=ev.target.closest && ev.target.closest('[data-di-cmd]');
    if(!b) return;
    ev.stopPropagation();
    const k=b.dataset.diCmd;
    if(k==='plus') diAnzahl(g,1);
    else if(k==='minus') diAnzahl(g,-1);
    else if(k==='gear') diDlg(g,true);
    else if(k==='cancel') diDlg(g,false);
    else if(k==='ok') diDlgOk(g);
  });
  diLegen(g);
  diZeichnen(g);
}
document.querySelectorAll('g[data-di]').forEach(g=>diInit(g));

// ---------------------------------  Zufallsgenerator (randomItem)
// ONE module for word and number. The original shows ALL views INSIDE the widget
// no dialog window, no dropdown menu.
//   normal     fields + rotate + footer
//   lessons   the lessons as tiles IN THE CELLS (4 per page, paging)
//   einst      set up columns/positions, type entries directly
const ZFW=888, ZFH=216, ZF_RAND=11, ZF_FO=11, ZF_FH=106, ZF_BH=49,
      ZF_FUSS=167, ZF_MAXPOS=99;
const ZF_FARB={
  orange:{flaeche:'#C4601C',licht:'#DD8A44',knopf:'#DC8B45',
          knopfkante:'#9A4712',feldkante:'#C9BDB2'},
  blue:{flaeche:'#1A56A8',licht:'#5A8ED8',knopf:'#4A82CE',
        knopfkante:'#123A72',feldkante:'#B6C2D2'}
};
function zfEsc(s){ return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;'); }
function zfAttr(s){ return zfEsc(s).replace(/"/g,'&quot;'); }
function zfD(g){
  if(!g._zf){
    g._zf={daten:JSON.parse(g.dataset.zfDaten||'[[]]'),
           idx:JSON.parse(g.dataset.zfIdx||'[0]'),
           anz:+g.dataset.zfAnz||5, edit:g.dataset.zfEdit==='1',
           stil:g.dataset.zfStil||'orange', sel:0, ohne:false, benutzt:[],
           modus:'normal', seite:0, sicher:null};
  }
  return g._zf;
}
let ZF_BIBDATEN=null;
function zfBibAlle(){
  if(ZF_BIBDATEN) return ZF_BIBDATEN;
  const el=document.getElementById('zf-bib');
  try{ ZF_BIBDATEN = el ? JSON.parse(el.textContent) : {}; }
  catch(e){ ZF_BIBDATEN = {}; }
  return ZF_BIBDATEN;
}
function zfBib(g){
  const bib=zfBibAlle()[g.dataset.zfBib||'']||{};
  return bib.sprachen||bib;
}
// Lesson content follows the same choice as the UI: a language pinned with
// `--lang` wins, otherwise the browser language, English as fallback. Without
// that, an English build would show English buttons and German lesson titles.
function zfLektionen(g){
  const s=zfBib(g), k=Object.keys(s);
  if(!k.length) return [];
  // Fallback is 'en', the same as the interface. The old 'de' contradicted
  // the comment right above it and would have shown German lessons on a PC
  // that reports no language at all.
  const nav=(UI_LANG_FIXED||navigator.language||'en').toLowerCase();
  const ex=nav.replace('-','_'), sprache=nav.split('-')[0];
  const find=f=>k.find(x=>f(x.toLowerCase()));
  const wahl=find(x=>x===ex) || find(x=>x.startsWith(sprache+'_'))
          || find(x=>x.startsWith(sprache))
          || find(x=>x.startsWith('en_gb')) || find(x=>x.startsWith('en'))
          || k[0];
  return s[wahl]||[];
}
function zfSpalten(g){ return Math.max(1,Math.min(8,zfD(g).daten.length)); }
function zfText(d,sp,i){
  if(!d.daten[sp]) return '';
  const v=d.daten[sp][i];
  return (v===undefined||v===null)?'':v;
}
function zfW(k,de){ const t=I18N[uiSprache]||I18N.en; return (t&&t[k])||de; }
const ZF_I18N={
 de:{zf_drehen:'Drehen',zf_alle:'Alle Spalten drehen',zf_entfernen:'Entfernen',
     zf_einr:'Einrichten',zf_menu:'Menü',zf_keinew:'Keine Wiederholung',
     zf_spalten:'Spalten',zf_positionen:'Positionen',zf_ok:'OK',
     zf_abbr:'Abbrechen',zf_neu:'Neu erstellen',
     zf_keinelek:'Keine Lektionen in dieser Datei'},
 en:{zf_drehen:'Roll',zf_alle:'Roll all columns',zf_entfernen:'Remove',
     zf_einr:'Set up',zf_menu:'Menu',zf_keinew:'No repetition',
     zf_spalten:'Columns',zf_positionen:'Items',zf_ok:'OK',
     zf_abbr:'Cancel',zf_neu:'Create new',
     zf_keinelek:'No lessons in this file'},
 fr:{zf_drehen:'Tourner',zf_alle:'Tourner toutes les colonnes',
     zf_entfernen:'Supprimer',zf_einr:'Configurer',zf_menu:'Menu',
     zf_keinew:'Sans répétition',zf_spalten:'Colonnes',
     zf_positionen:'Éléments',zf_ok:'OK',zf_abbr:'Annuler',
     zf_neu:'Créer',zf_keinelek:'Aucune leçon dans ce fichier'},
 es:{zf_drehen:'Girar',zf_alle:'Girar todas las columnas',
     zf_entfernen:'Quitar',zf_einr:'Configurar',zf_menu:'Menú',
     zf_keinew:'Sin repetición',zf_spalten:'Columnas',
     zf_positionen:'Elementos',zf_ok:'OK',zf_abbr:'Cancelar',
     zf_neu:'Crear',zf_keinelek:'No hay lecciones en este archivo'}
};
Object.keys(ZF_I18N).forEach(k=>{ if(I18N[k]) Object.assign(I18N[k],ZF_I18N[k]); });

// ---------- Bausteine
function zfFeldSvg(x,breite){
  return '<rect class="zf-feld" x="'+x.toFixed(1)+'" y="'+ZF_FO+'" width="'
    +breite.toFixed(1)+'" height="'+ZF_FH+'" rx="2" fill="#FFFFFF" stroke="#C9BDB2" stroke-width="1.4"/>'
    +'<rect x="'+(x+1.4).toFixed(1)+'" y="'+(ZF_FO+1.4)+'" width="'+(breite-2.8).toFixed(1)
    +'" height="'+(ZF_FH*0.34).toFixed(1)+'" rx="2" fill="#000000" opacity="0.035"/>';
}
function zfKnopfSvg(cmd,cx,label,breite){
  const f=ZF_FARB[zfD(document.body)?'orange':'orange']||ZF_FARB.orange;
  const w=breite||96;
  return '<g class="zf-dreh" data-zf-'+cmd[0]+'="'+cmd[1]+'" tabindex="0" role="button">'
    +'<rect x="'+(cx-w/2).toFixed(1)+'" y="'+(ZF_FO+ZF_FH+(ZF_BH-26)/2).toFixed(1)
    +'" width="'+w+'" height="26" rx="4" fill="'+f.knopf+'" stroke="'+f.knopfkante+'" stroke-width="1"/>'
    +'<text x="'+cx.toFixed(1)+'" y="'+(ZF_FO+ZF_FH+ZF_BH/2+1).toFixed(1)
    +'" text-anchor="middle" dominant-baseline="middle" font-family="Arial,Helvetica,sans-serif" '
    +'font-size="13" fill="#FFFFFF">'+zfEsc(label)+'</text></g>';
}
// ---------- Ansicht "normal"
function zfFelder(g){
  const d=zfD(g), k=zfSpalten(g);
  const breite=(ZFW-2*ZF_RAND-(k-1)*ZF_RAND)/k;
  let s='';
  for(let i=0;i<k;i++){
    const x=ZF_RAND+i*(breite+ZF_RAND), cx=x+breite/2;
    s+='<g data-zf-spalte="'+i+'">'+zfFeldSvg(x,breite)
      +'<text class="zf-wort" x="'+cx.toFixed(1)+'" y="'+(ZF_FO+ZF_FH/2).toFixed(1)
      +'" text-anchor="middle" dominant-baseline="middle" font-family="Arial,Helvetica,sans-serif" '
      +'fill="#1B1B1B" font-size="'+(ZF_FH*0.62).toFixed(1)+'">'
      +zfEsc(zfText(d,i,d.idx[i]||0))+'</text>'
      +'<g class="zf-dreh" data-zf-dreh="'+i+'" tabindex="0" role="button">'
      +'<rect x="'+(cx-48).toFixed(1)+'" y="'+(ZF_FO+ZF_FH+(ZF_BH-26)/2).toFixed(1)
      +'" width="96" height="26" rx="4" fill="#DC8B45" stroke="#9A4712" stroke-width="1"/>'
      +'<text x="'+cx.toFixed(1)+'" y="'+(ZF_FO+ZF_FH+ZF_BH/2+1).toFixed(1)
      +'" text-anchor="middle" dominant-baseline="middle" font-family="Arial,Helvetica,sans-serif" '
      +'font-size="13" fill="#FFFFFF">'+zfW('zf_drehen','Drehen')+'</text></g></g>';
  }
  return s;
}
// ---------- view "lessons": tiles IN THE CELLS (4 per page)
function zfKacheln(g){
  const d=zfD(g), lek=zfLektionen(g), proSeite=4;
  const seiten=Math.max(1,Math.ceil(lek.length/proSeite));
  if(d.seite===undefined) d.seite=0;
  d.seite=Math.max(0,Math.min(seiten-1,d.seite));
  let s='<rect x="'+ZF_RAND+'" y="'+ZF_FO+'" width="'+(ZFW-2*ZF_RAND)
    +'" height="'+ZF_FH+'" rx="2" fill="#EFEDEA" stroke="#C9BDB2" stroke-width="1.4"/>';
  if(!lek.length){
    s+='<text x="'+(ZFW/2)+'" y="'+(ZF_FO+ZF_FH/2)+'" text-anchor="middle" '
      +'dominant-baseline="middle" font-family="Arial,Helvetica,sans-serif" font-size="16" '
      +'fill="#6A6259">'+zfW('zf_keinelek','Keine Lektionen in dieser Datei')+'</text>';
  } else {
    const luecke=10, b=(ZFW-2*ZF_RAND-(proSeite-1)*luecke)/proSeite;
    for(let n=0;n<proSeite;n++){
      const i=d.seite*proSeite+n;
      if(i>=lek.length) break;
      const l=lek[i], x=ZF_RAND+n*(b+luecke), cx=x+b/2;
      const farbe=(l[2]==='zahlen')?'#1A56A8':'#C4601C';
      const zeichen=(l[2]==='zahlen')?'1 2 3':'abc';
      s+='<g class="zf-kachel" data-zf-lek="'+i+'" tabindex="0" role="button">'
        +'<rect x="'+x.toFixed(1)+'" y="'+(ZF_FO+6)+'" width="'+b.toFixed(1)+'" height="'+(ZF_FH-12)
        +'" rx="3" fill="#FFFFFF" stroke="#B9AFA4" stroke-width="1.2"/>'
        +'<circle cx="'+cx.toFixed(1)+'" cy="'+(ZF_FO+34)+'" r="17" fill="'+farbe+'"/>'
        +'<text x="'+cx.toFixed(1)+'" y="'+(ZF_FO+38)+'" text-anchor="middle" '
        +'font-family="Arial,Helvetica,sans-serif" font-size="11" fill="#FFFFFF">'+zeichen+'</text>'
        +'<text class="zf-klabel" x="'+cx.toFixed(1)+'" y="'+(ZF_FO+ZF_FH-18)+'" text-anchor="middle" '
        +'font-family="Arial,Helvetica,sans-serif" font-size="13" fill="#2E2A26">'
        +zfEsc(l[0])+'</text></g>';
    }
  }
  if(d.seite>0){
    s+='<g class="zf-blatt" data-zf-blatt="-1" tabindex="0" role="button">'
      +'<rect x="0" y="'+ZF_FO+'" width="14" height="'+ZF_FH+'" fill="#2E2A26" opacity="0.75"/>'
      +'<path d="M10,'+(ZF_FO+ZF_FH/2)+' l-5,6 l0,-12 z" fill="#FFFFFF"/></g>';
  }
  if(d.seite<seiten-1){
    s+='<g class="zf-blatt" data-zf-blatt="1" tabindex="0" role="button">'
      +'<rect x="'+(ZFW-14)+'" y="'+ZF_FO+'" width="14" height="'+ZF_FH+'" fill="#2E2A26" opacity="0.75"/>'
      +'<path d="M'+(ZFW-10)+','+(ZF_FO+ZF_FH/2)+' l5,6 l0,-12 z" fill="#FFFFFF"/></g>';
  }
  return s;
}
// ---------- view "set up": fields typeable, arrows bring the position
function zfEditFelder(g){
  const d=zfD(g), k=zfSpalten(g);
  const breite=(ZFW-2*ZF_RAND-(k-1)*ZF_RAND)/k;
  let s='', fo='';
  for(let i=0;i<k;i++){
    const x=ZF_RAND+i*(breite+ZF_RAND), cx=x+breite/2;
    const ay=ZF_FO+ZF_FH+(ZF_BH-24)/2;
    s+='<g data-zf-spalte="'+i+'">'+zfFeldSvg(x,breite)
      +'<g class="zf-pfeil" data-zf-pos="'+i+':-1" tabindex="0" role="button">'
      +'<rect x="'+(cx-26).toFixed(1)+'" y="'+ay.toFixed(1)+'" width="24" height="24" rx="3" fill="#FFFFFF" fill-opacity="0.16" stroke="#FFFFFF" stroke-opacity="0.5"/>'
      +'<path d="M'+(cx-19).toFixed(1)+','+(ay+15).toFixed(1)+' l5,-7 l5,7 z" fill="#FFFFFF"/></g>'
      +'<g class="zf-pfeil" data-zf-pos="'+i+':1" tabindex="0" role="button">'
      +'<rect x="'+(cx+2).toFixed(1)+'" y="'+ay.toFixed(1)+'" width="24" height="24" rx="3" fill="#FFFFFF" fill-opacity="0.16" stroke="#FFFFFF" stroke-opacity="0.5"/>'
      +'<path d="M'+(cx+9).toFixed(1)+','+(ay+9).toFixed(1)+' l5,7 l5,-7 z" fill="#FFFFFF"/></g>'
      +'<text x="'+(cx-34).toFixed(1)+'" y="'+(ay+13).toFixed(1)+'" text-anchor="end" font-family="Arial,Helvetica,sans-serif" font-size="11" fill="#FFFFFF" opacity="0.9">'
      +((d.idx[i]||0)+1)+'/'+d.anz+'</text></g>';
    fo+='<foreignObject class="zf-editfo" x="'+(x+3).toFixed(1)+'" y="'+(ZF_FO+3)+'" width="'
      +(breite-6).toFixed(1)+'" height="'+(ZF_FH-6)+'">'
      +'<div xmlns="http://www.w3.org/1999/xhtml" class="zf-editbox">'
      +'<input class="zf-inp" data-zf-inp="'+i+'" value="'+zfAttr(zfText(d,i,d.idx[i]||0))+'"/></div></foreignObject>';
  }
  return s+fo;
}
// ---------- footer per view
function zfTaste(cmd,x,breite,label,extra){
  // buttons of the views "set up" and "lessons". They carry the same
  // classes as the buttons of the normal view (.zf-box / .zf-flabel) so that
  // zfKnopfLayout() centres them TOO -- before, their label stood
  // left-aligned at x+8.
  return '<g class="zf-taste" data-zf-cmd="'+cmd+'" tabindex="0" role="button">'
    +'<rect class="zf-box" x="'+x+'" y="'+(ZF_FUSS+3)+'" width="'+breite
    +'" height="'+(ZFH-ZF_FUSS-6)+'" rx="4" fill="#FFFFFF" fill-opacity="'+(extra?'0.10':'0')+'"/>'
    +'<text class="zf-flabel" x="'+(x+8)+'" y="'+(ZF_FUSS+(ZFH-ZF_FUSS)/2+1)+'" '
    +'dominant-baseline="alphabetic" font-family="Arial,Helvetica,sans-serif" '
    +'font-size="14" fill="#EDEDF2">'+label+'</text></g>';
}
// gear as a path -- a circle is not a gear.
function zfZahnrad(cx,cy,r,zahn,zaehne,bohrung){
  r=r||6.4; zahn=zahn||2.6; zaehne=zaehne||8; bohrung=bohrung||2.4;
  const schritt=2*Math.PI/zaehne, teile=[];
  for(let i=0;i<zaehne;i++){
    const a=i*schritt;
    [[-0.26,r],[-0.13,r+zahn],[0.13,r+zahn],[0.26,r]].forEach(p=>{
      const w=a+p[0]*schritt, d=p[1];
      teile.push((cx+d*Math.cos(w)).toFixed(2)+','+(cy+d*Math.sin(w)).toFixed(2));
    });
  }
  return '<path class="zf-zahnrad" d="M'+teile.join(' L')+' Z" fill="#EDEDF2"'
    +' stroke="#EDEDF2" stroke-width="1.1" stroke-linejoin="round"/>'
    +'<circle cx="'+cx+'" cy="'+cy+'" r="'+bohrung+'" fill="#1A1A2E"/>';
}
function zfFuss(g){
  const d=zfD(g);
  const y=ZF_FUSS, ym=y+(ZFH-y)/2;
  let s='<path class="zf-fuss" d="M0,'+y+' H'+ZFW+' V'+(ZFH-6)+' A6,6 0 0 1 '+(ZFW-6)+','+ZFH
    +' H6 A6,6 0 0 1 0,'+(ZFH-6)+' Z" fill="#1A1A2E"/>';
  const t='font-family="Arial,Helvetica,sans-serif" font-size="14" fill="#EDEDF2"';
  if(d.modus==='lektionen'){
    s+=zfTaste('ok',560,72,'OK',1);
    s+=zfTaste('neu',640,200,zfW('zf_neu','Neu erstellen'),1);
    return s;
  }
  if(d.modus==='einst'){
    const st=(x,txt,cmd)=>zfTaste(cmd,x,30,txt,1);
    s+='<text x="20" y="'+(ym+1)+'" dominant-baseline="middle" '+t+'>'+zfW('zf_spalten','Spalten')+'</text>';
    s+=st(104,'−','sp-')+'<text x="150" y="'+(ym+1)+'" text-anchor="middle" dominant-baseline="middle" '+t+'>'+zfSpalten(g)+'</text>'+st(172,'+','sp+');
    s+='<text x="230" y="'+(ym+1)+'" dominant-baseline="middle" '+t+'>'+zfW('zf_positionen','Positionen')+'</text>';
    s+=st(338,'−','pos-')+'<text x="384" y="'+(ym+1)+'" text-anchor="middle" dominant-baseline="middle" '+t+'>'+d.anz+'</text>'+st(406,'+','pos+');
    s+=zfTaste('ok',600,72,'OK',1);
    s+=zfTaste('abbr',682,160,zfW('zf_abbr','Abbrechen'),1);
    return s;
  }
  // normal -- buttons tight around their content; icon + text as a PAIR (6 apart),
  // baseline on the cap height. The fine tuning is done by zfKnopfLayout() in the browser.
  const by=y+4, bh=ZFH-y-8, grund=ym+5;
  const knopf=(cmd,x,breite,text,ikon)=>'<g data-zf-cmd="'+cmd+'" class="zf-taste" tabindex="0" role="button">'
    +'<rect class="zf-box" x="'+x+'" y="'+by+'" width="'+breite+'" height="'+bh+'" rx="5" fill="#FFFFFF" fill-opacity="0.10"/>'
    +(ikon||'')
    +'<text class="zf-flabel" x="'+(x+10+(ikon?20:0))+'" y="'+grund+'" dominant-baseline="alphabetic" '+t+' tspan="">'+text+'</text></g>';
  const pfeil='<g class="zf-ikon" transform="translate(24,'+ym+')">'
    +'<path d="M-6,0 a6,6 0 1 1 1.8,4.3" fill="none" stroke="#EDEDF2" stroke-width="1.7" stroke-linecap="round"/>'
    +'<path d="M-7.2,-4.6 l1.6,4.4 l4.4,-0.9" fill="none" stroke="#EDEDF2" stroke-width="1.7" stroke-linecap="round"/></g>';
  const zahn='<g class="zf-ikon" data-ikon="rechts" transform="translate(338,'+ym+')">'+zfZahnrad(0,0,6,2.4)+'</g>';
  s+=knopf('alle',14,176,zfW('zf_alle','Alle Spalten drehen'),pfeil);
  s+=knopf('einst',198,132,zfW('zf_einr','Einrichten'),zahn);
  s+=knopf('menu',338,62,zfW('zf_menu','Menü'));
  s+='<path d="M412,'+(y+10)+' v'+(ZFH-y-20)+'" stroke="#EDEDF2" stroke-width="1" opacity="0.5"/>';
  s+='<g data-zf-cmd="wieder" class="zf-taste" tabindex="0" role="button">'
    +'<rect class="zf-haken" x="424" y="'+(ym-6)+'" width="12" height="12" rx="2" fill="#FFFFFF" stroke="#9A9AA8" stroke-width="1"/>'
    +'<path class="zf-hakenstrich" d="M426.5,'+ym+' l3,3.5 l6,-7" fill="none" stroke="#1A1A2E" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="display:none"/>'
    +'<text class="zf-flabel" x="444" y="'+grund+'" dominant-baseline="alphabetic" '+t+'>'+zfW('zf_keinew','Keine Wiederholung')+'</text></g>';
  return s;
}
// ---------- Zeichnen
function zfRender(g){
  const d=zfD(g);
  const box=g.querySelector('[data-zf-felder]'), fuss=g.querySelector('[data-zf-fuss]');
  if(box){
    if(d.modus==='lektionen') box.innerHTML=zfKacheln(g);
    else if(d.modus==='einst') box.innerHTML=zfEditFelder(g);
    else box.innerHTML=zfFelder(g);
  }
  if(fuss) fuss.innerHTML=zfFuss(g);
  zfPass(g);
  zfKnopfLayout(g);
  zfHaken(g);
}
function zfPass(g){
  g.querySelectorAll('.zf-wort,.zf-klabel,.zf-flabel').forEach(t=>{
    let feld=t.parentNode.querySelector('.zf-feld');
    let rand=12;
    if(!feld){
      if(t.classList && t.classList.contains('zf-flabel')){
        // button label: shrink only on the REAL button box. In the
        // checkbox row the first <rect> is the checkbox (12 wide) --
        // measured against that, "no repetition" shrank to a thumbnail
        feld=t.parentNode.querySelector('.zf-box');
        rand=14;
        if(!feld) return;             // keine Begrenzung -> Groesse bleibt
      } else {                        // Kachel: Rechteck daneben
        feld=t.parentNode.querySelector('rect');
        rand=10;
      }
    }
    if(!feld) return;
    const w=parseFloat(feld.getAttribute('width'))-rand;
    let fs=parseFloat(t.getAttribute('font-size'))||60, n=0;
    while(t.getComputedTextLength && t.getComputedTextLength()>w && fs>7 && n<60){
      fs*=0.93; t.setAttribute('font-size',fs.toFixed(1)); n++;
    }
  });
}
// fine tuning of the footer buttons: baseline from the MEASURED ink
// (canvas: actualBoundingBoxAscent/Descent) and icon+text centred as a pair.
// Reason: "central" centres the em box, not the eye -- the text sat
// visibly too low.
function zfKnopfLayout(g){
  const cv=document.createElement('canvas').getContext('2d');
  g.querySelectorAll('.zf-taste').forEach(btn=>{
    const r=btn.querySelector('.zf-box'), t=btn.querySelector('.zf-flabel');
    if(!t) return;
    const bandMitte=ZF_FUSS+(ZFH-ZF_FUSS)/2;
    const bx=r?+r.getAttribute('x'):null, bw=r?+r.getAttribute('width'):0;
    const by=r?+r.getAttribute('y'):bandMitte, bh=r?+r.getAttribute('height'):0;
    const mitteY=by+bh/2;
    const fs=parseFloat(t.getAttribute('font-size'))||14;
    cv.font=fs+'px Arial, Helvetica, sans-serif';
    const m=cv.measureText(t.textContent||'');
    const asc=(m.actualBoundingBoxAscent!==undefined)?m.actualBoundingBoxAscent:fs*0.72;
    const des=(m.actualBoundingBoxDescent!==undefined)?m.actualBoundingBoxDescent:0;
    t.setAttribute('dominant-baseline','alphabetic');
    t.setAttribute('y',(mitteY+(asc-des)/2).toFixed(2));
    const tw=(t.getComputedTextLength?t.getComputedTextLength():m.width)||0;
    const ik=btn.querySelector('.zf-ikon');
    if(ik && bx===null){ return; }
    if(ik){
      // the icon stands LEFT or RIGHT of the word depending on the button (original:
      // circular arrow left, gear right) -- the whole block is centred.
      const iw=14, gap=(ik.dataset.ikon==='rechts')?9:6, x0=bx+(bw-(iw+gap+tw))/2;
      const rechts=(ik.dataset.ikon==='rechts');
      if(rechts){
        t.setAttribute('text-anchor','start');
        t.setAttribute('x',x0.toFixed(2));
        ik.setAttribute('transform','translate('+(x0+tw+gap+iw/2).toFixed(2)+','+mitteY.toFixed(2)+')');
      } else {
        ik.setAttribute('transform','translate('+(x0+iw/2).toFixed(2)+','+mitteY.toFixed(2)+')');
        t.setAttribute('text-anchor','start');
        t.setAttribute('x',(x0+iw+gap).toFixed(2));
      }
    } else if(bx!==null){
      t.setAttribute('text-anchor','middle');
      t.setAttribute('x',(bx+bw/2).toFixed(2));
    }
  });
}
function zfHaken(g){
  const d=zfD(g), h=g.querySelector('[data-zf-cmd="wieder"] .zf-hakenstrich');
  if(h) h.style.display=d.ohne?'':'none';
}
// ---------- roll: fix the result IMMEDIATELY, the display only rolls
function zfRolle(g,sp,ziel){
  const d=zfD(g);
  d.idx[sp]=ziel; zfStand(g);
  const feld=g.querySelector('[data-zf-spalte="'+sp+'"] .zf-wort');
  if(!feld || window.ZF_OHNE_ANIM){ zfRender(g); return; }
  // ONE timer PER COLUMN. Before there was only one: when rolling all columns
  // every further call cancelled the running one, and only the LAST column
  // rolled. Only when all are done is redrawn
  // gezeichnet.
  g._zfRoll=g._zfRoll||{};
  if(g._zfRoll[sp]) clearInterval(g._zfRoll[sp]);
  const n=Math.max(1,d.anz), t0=Date.now(), dauer=480;
  g._zfRoll[sp]=setInterval(()=>{
    if(Date.now()-t0>=dauer){
      clearInterval(g._zfRoll[sp]); delete g._zfRoll[sp];
      if(!Object.keys(g._zfRoll).length){ g._zfRoll=null; zfRender(g); }
      return;
    }
    feld.textContent=zfText(d,sp,Math.floor(Math.random()*n));
  },45);
}
function zfDrehen(g,sp){
  const d=zfD(g), n=Math.max(1,d.anz);
  if(d.ohne){
    const b=d.benutzt[sp]||(d.benutzt[sp]=[]);
    let frei=[];
    for(let i=0;i<n;i++) if(b.indexOf(i)<0 && zfText(d,sp,i)!=='') frei.push(i);
    if(!frei.length){
      d.benutzt[sp]=[];
      for(let i=0;i<n;i++) if(zfText(d,sp,i)!=='') frei.push(i);
    }
    if(!frei.length){ zfRender(g); return; }
    const w=frei[Math.floor(Math.random()*frei.length)];
    d.benutzt[sp].push(w); zfRolle(g,sp,w); return;
  }
  let i=Math.floor(Math.random()*n);
  if(zfText(d,sp,i)===''&&n>1){
    let c=0;
    while(zfText(d,sp,i)===''&&c<n){ i=(i+1)%n; c++; }
  }
  zfRolle(g,sp,i);
}
function zfAlle(g){ for(let i=0;i<zfSpalten(g);i++) zfDrehen(g,i); }
// ---------- Modus
function zfModus(g,m){
  const d=zfD(g);
  if(m==='einst' && d.modus!=='einst') d.sicher=JSON.stringify(d.daten);
  d.modus=m; d.seite=0;
  zfRender(g);
}
function zfLaden(g,i){
  const lek=zfLektionen(g), l=lek[i];
  if(!l) return;
  const d=zfD(g);
  const trenn=String.fromCharCode(31);
  d.daten=l[1].map(s=>s.split(trenn));
  d.anz=Math.max.apply(null,d.daten.map(c=>c.length));
  d.daten=d.daten.map(c=>{ const k=c.slice(0,d.anz); while(k.length<d.anz) k.push(''); return k; });
  d.idx=d.daten.map(()=>0); d.benutzt=[]; d.sel=0;
  zfStand(g); zfModus(g,'normal');
}
function zfNeu(g){
  const d=zfD(g);
  d.daten=[['','','','','']]; d.anz=5; d.idx=[0]; d.benutzt=[]; d.sel=0;
  zfStand(g); zfModus(g,'einst');
}
function zfStand(g){
  const d=zfD(g);
  g.dataset.zfDaten=JSON.stringify(d.daten);
  g.dataset.zfIdx=JSON.stringify(d.idx);
  g.dataset.zfAnz=d.anz; g.dataset.zfSpalten=d.daten.length;
}
// ---------- Start
function zfInit(g){
  zfD(g);
  g.addEventListener('click',ev=>{
    const b=ev.target.closest && ev.target.closest(
      '[data-zf-cmd],[data-zf-dreh],[data-zf-pos],[data-zf-lek],[data-zf-blatt]');
    if(!b) return;
    ev.stopPropagation();
    const d=zfD(g);
    if(b.dataset.zfDreh!==undefined){ d.sel=+b.dataset.zfDreh; zfDrehen(g,d.sel); return; }
    if(b.dataset.zfLek!==undefined){ zfLaden(g,+b.dataset.zfLek); return; }
    if(b.dataset.zfBlatt!==undefined){ d.seite+=+b.dataset.zfBlatt; zfRender(g); return; }
    if(b.dataset.zfPos!==undefined){
      const teile=b.dataset.zfPos.split(':'), sp=+teile[0], richt=+teile[1];
      let i=(d.idx[sp]||0)+richt;
      if(i<0) i=0;
      if(i>d.anz-1) i=d.anz-1;
      d.idx[sp]=i; zfStand(g); zfRender(g);   // leere Zelle nach vorn holen, tippen
      return;
    }
    const k=b.dataset.zfCmd;
    if(k==='alle') zfAlle(g);
    else if(k==='einst') zfModus(g,'einst');
    else if(k==='menu') zfModus(g,'lektionen');
    else if(k==='wieder'){ d.ohne=!d.ohne; d.benutzt=[]; zfHaken(g); }
    else if(k==='ok') zfModus(g,'normal');
    else if(k==='abbr'){
      if(d.sicher){ try{ d.daten=JSON.parse(d.sicher); }catch(e){} }
      d.anz=d.daten.length?Math.max.apply(null,d.daten.map(c=>c.length)):5;
      d.idx=d.daten.map(()=>0); zfStand(g); zfModus(g,'normal');
    }
    else if(k==='neu') zfNeu(g);
    else if(k==='sp-'){ zfSpaltenWert(g,-1); }
    else if(k==='sp+'){ zfSpaltenWert(g,1); }
    else if(k==='pos-'){ zfPosWert(g,-1); }
    else if(k==='pos+'){ zfPosWert(g,1); }
  });
  g.addEventListener('input',ev=>{
    const i=ev.target.closest && ev.target.closest('[data-zf-inp]');
    if(!i) return;
    const sp=+i.dataset.zfInp, d=zfD(g);
    d.daten[sp][d.idx[sp]||0]=i.value;
    zfStand(g);
  });
  // confirm typing: enter or leave the field. Before, the focus stayed in the
  // field -- then no click arrived any more:
  // "when you write text into a new field ... you cannot click OK").
  const zfUebernehmen=ev=>{
    const i=ev.target.closest && ev.target.closest('[data-zf-inp]');
    if(!i) return;
    if(ev.type==='keydown' && ev.key!=='Enter') return;
    i.blur();
    zfRender(g);
  };
  g.addEventListener('keydown',zfUebernehmen);
  g.addEventListener('focusout',zfUebernehmen);
  zfRender(g);
  if(zfD(g).edit) zfModus(g,'einst');
}
function zfSpaltenWert(g,diff){
  const d=zfD(g);
  let k=zfSpalten(g)+diff;
  k=Math.max(1,Math.min(8,k));
  while(d.daten.length<k) d.daten.push((new Array(d.anz)).fill(''));
  while(d.daten.length>k) d.daten.pop();
  d.idx=d.idx.slice(0,k); while(d.idx.length<k) d.idx.push(0);
  zfStand(g); zfRender(g);
}
function zfPosWert(g,diff){
  const d=zfD(g);
  d.anz=Math.max(1,Math.min(ZF_MAXPOS,d.anz+diff));
  d.daten=d.daten.map(c=>{ const k=c.slice(0,d.anz); while(k.length<d.anz) k.push(''); return k; });
  d.idx=d.idx.map(i=>Math.min(i,d.anz-1));
  zfStand(g); zfRender(g);
}
document.querySelectorAll('g[data-zf]').forEach(g=>zfInit(g));
// The translation already ran before this block -- pull the labels of the
// footer along here (zfRender sets the fields itself anyway).
(function(){
  const t=I18N[uiSprache]||I18N.en;
  document.querySelectorAll('g[data-zf] [data-i18n]').forEach(el=>{
    const w=t[el.dataset.i18n]; if(w) el.textContent=w;
  });
})();

// -------------------------------------- Abstimmungs-Widget (VotingWidget)
// behaviour derived from the original capture:
//   start -> countdown 3-2-1 -> vote (click on a pill = 1 vote)
//   stop halts, does NOT reset; starting again continues
//   reset (3rd button from the right) clears the votes and returns to the start
// states: idle -> count -> live <-> stopped; reset leads to idle.
function vwD(g){
  if(!g._vw){
    g._vw={votes:[], phase:'idle', view:g.dataset.view||'results',
           start:g.dataset.view||'results',
           pct:g.dataset.pct==='1', ans:g.dataset.ans==='1',
           farben:(g.dataset.farbe||'').split(';'),
           lbl:(g.dataset.lbl||'').split(';'),
           nr:g.dataset.nr||'numbers',
           anzahl:parseInt(g.dataset.anz||'3',10), t:null, cd:0};
  }
  return g._vw;
}
function vwAnz(d){ return d.votes.length; }
// pills: count and label are changeable in the gear dialog. Numbers
// are named 1..n, letters A.. (the letters A..x should label the pills
// umschriften -- ja").
const VW_PALETTE=['#1e91f9','#d95913','#82226f','#d32f2f','#2f9e44',
                  '#c9a227','#4a4ad8','#8d6bd8','#00a5b5','#d94f9c'];
const VW_MAX=10;                 // most options, numbers or letters A..J
function vwPillen(g){
  const d=vwD(g);
  let s='';
  for(let i=0;i<d.anzahl;i++){
    const far=d.farben[i] || VW_PALETTE[i % VW_PALETTE.length];
    const txt=(d.nr==='letters')? String.fromCharCode(65+i) : String(i+1);
    const lab=d.lbl[i] || txt;
    s+='<button class="vw-pill" data-vwvote="'+i+'" style="--c:'+far+'"'
      +' title="'+lab+'">'+txt+'</button>';
  }
  const box=g.querySelector('[data-vwpills]');
  const kbox=g.querySelector('[data-vkpillen]');
  if(box) box.innerHTML=s;
  if(kbox) kbox.innerHTML=s;
}
// compact view: dimensions from the original captures (340 wide; height
// 112 + rows*54 + 22). --k is the factor on this reference size.
function vwKompaktMasse(g){
  const vk=g.querySelector('[data-vk]');
  const w=parseFloat(g.dataset.w), h=parseFloat(g.dataset.h);
  const d=vwD(g);
  const reihen=Math.ceil(d.anzahl/5);
  const hoehe=112+reihen*54+22;
  const k=Math.min(1, w/340, (h>0? h/hoehe : 1));
  if(vk){
    vk.style.setProperty('--k', k.toFixed(3));
    vk.style.setProperty('--vkh', hoehe+'px');
  }
}
function vwVerschieden(d){
  let n=0;
  for(let i=0;i<vwN(d);i++){ if(d.votes.filter(q=>q===i).length) n++; }
  return n;
}
// Umschalter normal <-> kompakt (Vollbild-Knopf in beiden Ansichten).
function vwModus(g, modus){
  const win=g.querySelector('.vw-win'), vk=g.querySelector('[data-vk]');
  if(!win||!vk) return;
  if(modus===undefined) modus=(g._vwmodus==='kompakt')?'normal':'kompakt';
  g._vwmodus=modus;
  const kompakt=(modus==='kompakt');
  win.hidden=kompakt;
  vk.hidden=!kompakt;
  if(kompakt) vwKompaktMasse(g);
  vwRender(g);
}
function vwProz(d,i){ const n=vwAnz(d)||1; return Math.round(100*d.votes.filter(v=>v===i).length/n); }
function vwSektor(cx,cy,r,a0,a1,c){
  const px=a=>cx+r*Math.cos(a), py=a=>cy+r*Math.sin(a);
  const gross=(a1-a0)>Math.PI?1:0;
  return '<path d="M'+cx+','+cy+' L'+px(a0).toFixed(2)+','+py(a0).toFixed(2)
    +' A'+r+','+r+' 0 '+gross+' 1 '+px(a1).toFixed(2)+','+py(a1).toFixed(2)
    +' Z" fill="'+c+'"/>';
}
function vwN(d){ return Math.max(1, d.anzahl||3); }
function vwFarbe(d,i){ return d.farben[i] || VW_PALETTE[i % VW_PALETTE.length]; }
function vwLabel(d,i){
  return d.lbl[i] || ((d.nr==='letters')? String.fromCharCode(65+i) : String(i+1));
}
function vwLegende(d,x,y,mitProzent){
  // Only the ACTIVE answers: the XML may contain more <VotingData> than
  // are shown (one sample p.1: 10 answers, dialog set to 3 -- the
  // legend still showed all ten). Line spacing and font shrink
  // with the count so that 10 entries do not run out of the image.
  const n=vwN(d), ab=Math.min(31, 300/n), fs=(n<=5)?19:14;
  let out='';
  for(let i=0;i<n;i++){
    const v=d.votes.filter(q=>q===i).length;
    const w=mitProzent? vwProz(d,i)+' %' : String(v);
    out+='<circle cx="'+x+'" cy="'+(y+i*ab)+'" r="'+(fs/2.1).toFixed(1)
      +'" fill="'+vwFarbe(d,i)+'"/>'
      +'<text x="'+(x+22)+'" y="'+(y+i*ab+fs*0.35).toFixed(1)
      +'" fill="#e9e7ef" font-size="'+fs
      +'" font-family="Arial,Helvetica,sans-serif">'+w+'</text>';
  }
  return out;
}
function vwOptZeile(d,art){
  const an = art==='pct'? d.pct : d.ans;
  const lab= art==='pct'? i18n('vw_pct') : i18n('vw_answers');
  return '<div class="vw-opt"><label><input type="checkbox" data-vwopt="'+art+'"'
    +(an?' checked':'')+'> '+lab+'</label></div>';
}
// pie chart (dimensions from the video: centre 299/247, r 169, legend x 530)
function vwPie(d){
  const n=vwAnz(d); let a=-Math.PI/2, s='';
  for(let i=0;i<vwN(d);i++){
    const v=d.votes.filter(q=>q===i).length;
    if(!v) continue;
    // Only ONE answer with votes = full circle: a sector over 360 degrees has
    // identical start and end point and is not drawn by the browser
    // (measured: path in the DOM, pie invisible).
    if(v===n){ s+='<circle cx="299" cy="247" r="169" fill="'+vwFarbe(d,i)+'"/>'; break; }
    const b=a+2*Math.PI*v/(n||1);
    s+=vwSektor(299,247,169,a,b,vwFarbe(d,i)); a=b;
  }
  if(!n) s='<circle cx="299" cy="247" r="169" fill="none" stroke="#3a3846" stroke-width="2"/>';
  return '<div class="vw-chart"><svg viewBox="0 0 642 520">'+s
    +vwLegende(d,530,209,d.pct)+'</svg></div>'+vwOptZeile(d,'pct');
}
// bar chart (plot 118..493 x 117..349, columns 104 wide from x 132)
function vwBar(d){
  const n=vwN(d), werte=[];
  for(let i=0;i<n;i++) werte.push(d.votes.filter(q=>q===i).length);
  const max=Math.max(1,...werte);
  const schritt=(max<=8)?2:Math.max(2,Math.ceil(max/6));
  const oben=Math.ceil(max/schritt)*schritt;
  const L=118,R=493,O=117,U=349;
  const y=v=>U-(U-O)*v/oben;
  let s='';
  for(let v=0;v<=oben;v+=schritt){
    const yy=y(v);
    s+='<line x1="'+L+'" y1="'+yy.toFixed(2)+'" x2="'+R+'" y2="'+yy.toFixed(2)
      +'" stroke="#4a4753" stroke-width="1.5"/>'
      +'<text x="'+(L-12)+'" y="'+(yy+6).toFixed(2)+'" fill="#cfccd6" font-size="17"'
      +' text-anchor="end" font-family="Arial">'+v+'</text>';
  }
  // bar width from the number of answers (before it was fixed at 104 px -> with ten
  // options the bars ran over the edge and into the legend).
  const feld=(R-L)/n, bw=feld*0.78, fs=(n<=4)?18:((n<=6)?14:11);
  for(let i=0;i<n;i++){
    const cx=L+feld*(i+0.5), yy=y(werte[i]);
    s+='<rect x="'+(cx-bw/2).toFixed(1)+'" y="'+yy.toFixed(2)+'" width="'+bw.toFixed(1)
      +'" height="'+(U-yy).toFixed(2)+'" fill="'+vwFarbe(d,i)+'"/>';
    // adapt the label to the bar width (otherwise ten answers write
    // over each other); overly long names are shortened.
    let lab=vwLabel(d,i);
    const maxz=Math.max(2,Math.floor(bw/(fs*0.58)));
    if(lab.length>maxz) lab=lab.slice(0,Math.max(1,maxz-1))+'…';
    s+='<text x="'+cx.toFixed(1)+'" y="'+(U+28)+'" fill="#cfccd6" font-size="'+fs
      +'" text-anchor="middle" font-family="Arial">'+lab+'</text>';
  }
  return '<div class="vw-chart"><svg viewBox="0 0 642 520">'+s
    +vwLegende(d,530,209,d.pct)+'</svg></div>'+vwOptZeile(d,'pct');
}
// Tabelle = "Abstimmung | Anzahl" (Farbe + Zahl)
function vwTabelle(d){
  let rows='';
  for(let i=0;i<vwN(d);i++){
    const v=d.votes.filter(q=>q===i).length;
    rows+='<tr><td><span class="vw-dot" style="background:'+vwFarbe(d,i)
      +'"></span></td><td>'+(d.pct? vwProz(d,i)+' %' : v)+'</td></tr>';
  }
  return '<div class="vw-tbl"><table><tr><th>'+i18n('vw_option')+'</th><th>'
    +i18n('vw_count')+'</th></tr>'+rows+'</table></div>'+vwOptZeile(d,'ans');
}
// results = one row per vote (handset 1..n according to SessionType)
function vwErgebnisse(d){
  let rows='';
  d.votes.forEach((v,i)=>{
    const nr = (d.nr==='letters')? String.fromCharCode(65+i) : String(i+1);
    const ant= d.ans? (d.lbl[v]||'') : '<span class="vw-haken">✓</span>';
    rows+='<tr><td>'+nr+'</td><td>'+ant+'</td></tr>';
  });
  return '<div class="vw-tbl"><table><tr><th>'+i18n('vw_handset')+'</th><th>'
    +i18n('vw_answer')+'</th></tr>'+rows+'</table></div>'+vwOptZeile(d,'ans');
}
function vwCountdown(d){
  const rest=Math.max(0,d.cd-Date.now())/1000;
  const z=Math.max(1,Math.ceil(rest));
  const anteil=rest-Math.floor(rest);
  const r=182, C=2*Math.PI*r;
  return '<div class="vw-cd"><svg viewBox="0 0 642 520">'
    +'<circle cx="320" cy="233" r="'+r+'" fill="none" stroke="#1e91f9"'
    +' stroke-width="14" stroke-linecap="round"'
    +' stroke-dasharray="'+(C*anteil).toFixed(1)+' '+C.toFixed(1)+'"'
    +' transform="rotate(-90 320 233)"/>'
    +'<text x="320" y="233" fill="#ffffff" font-size="200" font-weight="700"'
    +' text-anchor="middle" dominant-baseline="central" font-family="Arial">'+z+'</text>'
    +'</svg></div>';
}
function vwRender(g){
  const d=vwD(g);
  const stage=g.querySelector('[data-vwstage]');
  const hdr=g.querySelector('[data-vwhdr]');
  const views=g.querySelector('[data-vwviews]');
  const st=g.querySelector('.vw-start');
  if(st) st.dataset.ph=d.phase;
  const stk=g.querySelector('.vk-start');
  if(stk) stk.dataset.ph=d.phase;
  const zk=g.querySelector('[data-vkzahl]');
  if(zk) zk.textContent=vwAnz(d);
  if(hdr) hdr.textContent = (d.phase==='idle')? i18n('vw_nosession')
      : i18n('vw_total')+' '+vwAnz(d);
  if(views){
    // The four view buttons only appear with the vote (in the
    // original they are missing when idle AND during the countdown).
    views.hidden = (d.phase==='idle' || d.phase==='count');
    views.querySelectorAll('[data-vwview]').forEach(b=>{
      b.dataset.an = (b.dataset.vwview===d.view)?'1':'0'; });
  }
  if(!g._vwpillen || g._vwanz!==d.anzahl || g._vwnr!==d.nr){
    g._vwanz=d.anzahl; g._vwnr=d.nr; g._vwpillen=1; vwPillen(g);
  }
  g.querySelectorAll('.vw-pill').forEach(b=>{ b.disabled=(d.phase!=='live'); });
  if(!stage) return;
  if(d.phase==='idle'){ stage.innerHTML='<div class="vw-hint">'+i18n('vw_hint')+'</div>'; return; }
  if(d.phase==='count'){ stage.innerHTML=vwCountdown(d); return; }
  if(d.phase==='live' && !vwAnz(d)){
    stage.innerHTML='<div class="vw-hint">'+i18n('vw_vote')+'</div>'; return; }
  if(d.view==='pie') stage.innerHTML=vwPie(d);
  else if(d.view==='bar') stage.innerHTML=vwBar(d);
  else if(d.view==='table') stage.innerHTML=vwTabelle(d);
  else stage.innerHTML=vwErgebnisse(d);
}
function vwStart(g){
  const d=vwD(g);
  if(d.phase==='live'||d.phase==='count'){ vwStop(g); return; }
  d.phase='count'; d.cd=Date.now()+3050;
  clearInterval(d.t);
  d.t=setInterval(()=>{
    if(Date.now()>=d.cd){ clearInterval(d.t); d.t=null; d.phase='live'; }
    vwRender(g);
  },60);
  vwRender(g);
}
function vwStop(g){
  const d=vwD(g);
  clearInterval(d.t); d.t=null;
  if(d.phase!=='idle') d.phase='stopped';
  vwRender(g);
}
function vwReset(g){
  const d=vwD(g);
  clearInterval(d.t); d.t=null;
  d.votes=[]; d.phase='idle'; d.view=d.start;
  vwRender(g);
}
// fullscreen: stretch the widget over the whole page (original: fills the
// screen). The stored transform is kept for resetting.
function vwFull(g){
  // fullscreen = compact view (as in the original captures), a second
  // click back. IMPORTANT: even an ALREADY compact widget (page 2,
  // ActiveView="MinimisedResults") must expand -- before, the button did
  // nothing there because both states were "compact".
  vwModus(g);
}
function vwDlg(g, auf){
  const box=g.querySelector('[data-vwdlg]');
  if(!box) return;
  const d=vwD(g);
  if(auf){
    const n=Math.max(2, Math.min(VW_MAX, d.anzahl||3));
    box.querySelectorAll('[data-vwnr]').forEach(r=>{ r.checked=(r.value===d.nr); });
    const z=box.querySelector('[data-vwanz]');        // "1 to [4]"
    if(z) z.value=n;
    const l=box.querySelector('[data-vwanzl]');       // "A to [D]"
    if(l) l.value=String.fromCharCode(64+n);
    box.hidden=false;
    return;
  }
  box.hidden=true;
}
function vwDlgOk(g){
  const box=g.querySelector('[data-vwdlg]');
  if(!box) return;
  const d=vwD(g);
  const r=[...box.querySelectorAll('[data-vwnr]')].find(x=>x.checked);
  if(r) d.nr=r.value;
  let anzahl=d.anzahl;
  if(d.nr==='letters'){
    // "A to D": the letter names the LAST option -- D means four options
    const l=box.querySelector('[data-vwanzl]');
    const ch=((l && l.value)||'').trim().toUpperCase();
    const i=ch.length===1 ? ch.charCodeAt(0)-64 : 0;
    if(i>=1) anzahl=i;                // 'A' falls through to the minimum below
  }else{
    const z=box.querySelector('[data-vwanz]');
    const i=parseInt((z && z.value)||'', 10);
    if(!isNaN(i)) anzahl=i;
  }
  if(!(anzahl>=2)) anzahl=2;
  if(anzahl>VW_MAX) anzahl=VW_MAX;
  d.anzahl=anzahl;
  box.hidden=true;
  vwRender(g);
}
function vwInit(g){
  vwD(g);
  g.addEventListener('click',ev=>{
    const t=ev.target;
    if(!t || !t.closest) return;
    const p=t.closest('[data-vwvote]');
    if(p){
      ev.stopPropagation();
      const d=vwD(g);
      if(d.phase==='live'){ d.votes.push(parseInt(p.dataset.vwvote,10)); vwRender(g); }
      return;
    }
    const v=t.closest('[data-vwview]');
    if(v){ vwD(g).view=v.dataset.vwview; vwRender(g); return; }
    const c=t.closest('[data-vwcmd]');
    if(!c) return;
    const k=c.dataset.vwcmd;
    if(k==='start') vwStart(g);
    else if(k==='reset') vwReset(g);
    else if(k==='full') vwFull(g);
    else if(k==='settings') vwDlg(g,true);
    else if(k==='dlgcancel') vwDlg(g,false);
    else if(k==='dlgok'){ vwDlgOk(g); }
  });
  g.addEventListener('change',ev=>{
    const o=ev.target.closest && ev.target.closest('[data-vwopt]'); if(!o) return;
    const d=vwD(g);
    if(o.dataset.vwopt==='pct') d.pct=o.checked; else d.ans=o.checked;
    vwRender(g);
  });
  const win0=g.querySelector('.vw-win');
  g._vwmodus=(win0 && win0.dataset.mini==='1')?'kompakt':'normal';
  vwModus(g, g._vwmodus);
}
document.querySelectorAll('g[data-vw]').forEach(g=>vwInit(g));

const PZS=[0,52,46,40];           // Zielkachel je Level (wie im Original)
const PZTAKT=3000;                // Auto-Reveal: 3 s pro Kachel
function pzKante(r,c,waag,seed){
  const v=(r*73856093 ^ c*19349663 ^ (waag?83492791:0) ^ seed)>>>0;
  return ((v>>>7)&1)===1;
}
function pzPfad(x,y,tw,th,dirn){
  const K=[[[x,y],[1,0],tw,[0,-1]],[[x+tw,y],[0,1],th,[1,0]],
           [[x+tw,y+th],[-1,0],tw,[0,1]],[[x,y+th],[0,-1],th,[-1,0]]];
  const f=n=>Number(n).toFixed(2);
  let d=`M${f(x)},${f(y)}`;
  K.forEach((e,i)=>{
    const p0=e[0],dv=e[1],ln=e[2],nm=e[3],dr=dirn[i];
    const pt=(t,o)=>[p0[0]+dv[0]*t*ln+nm[0]*o, p0[1]+dv[1]*t*ln+nm[1]*o];
    if(!dr){const q=pt(1,0); d+=`L${f(q[0])},${f(q[1])}`; return;}
    const s=0.34*dr*ln, a=pt(0.33,0), c1=pt(0.38,s), c2=pt(0.62,s),
          b=pt(0.67,0), e2=pt(1,0);
    d+=`L${f(a[0])},${f(a[1])}C${f(c1[0])},${f(c1[1])} ${f(c2[0])},${f(c2[1])}`
      +` ${f(b[0])},${f(b[1])}L${f(e2[0])},${f(e2[1])}`;
  });
  return d+'Z';
}
function pzBauen(g){
  const seed=+g.dataset.pz, w=+g.dataset.pzw, h=+g.dataset.pzh;
  const level=+g.dataset.level, quad=g.dataset.shape==='quadrat';
  const fuell=g.dataset.cover, linie=g.dataset.lcol;
  let zeilen=+g.dataset.rows, spalten=+g.dataset.cols;
  if(g.dataset.grid==='level'){                 // Levelgroesse -> Raster neu
    const s=PZS[level]||40;
    spalten=Math.max(1,Math.round(w/s));
    zeilen=Math.max(1,Math.round(h/s));
    g.dataset.rows=zeilen; g.dataset.cols=spalten;
  }
  const tw=w/spalten, th=h/zeilen;
  const weg=[];
  (g.dataset.weg||'').split(';').forEach(t=>{
    if(/^\\d+:\\d+$/.test(t)) weg.push(t);
  });
  const alt=g.querySelector('.pz-tiles');
  const box=document.createElementNS('http://www.w3.org/2000/svg','g');
  box.setAttribute('class','pz-tiles');
  for(let r=0;r<zeilen;r++) for(let c=0;c<spalten;c++){
    const dirn=[0,0,0,0];
    if(!quad){
      if(r>0)          dirn[0]=pzKante(r,c,true,seed)?-1:1;
      if(r<zeilen-1)   dirn[2]=pzKante(r+1,c,true,seed)?1:-1;
      if(c>0)          dirn[3]=pzKante(r,c,false,seed)?-1:1;
      if(c<spalten-1)  dirn[1]=pzKante(r,c+1,false,seed)?1:-1;
    }
    const p=document.createElementNS('http://www.w3.org/2000/svg','path');
    p.setAttribute('class','pz-t'); p.dataset.r=r; p.dataset.c=c;
    if(weg.includes(r+':'+c)) p.dataset.rm='1';
    p.setAttribute('d',pzPfad(c*tw,r*th,tw,th,dirn));
    p.setAttribute('stroke-width','1.4');
    pzSetzen(g, p, weg.includes(r+':'+c));
    box.appendChild(p);
  }
  if(alt) alt.remove();
  g.insertBefore(box, g.firstChild);
}
// Reveal a tile (off=true) or COVER it again (off=false).
// Revealed means: colour and outline gone, area stays clickable.
function pzSetzen(z, t, off){
  if(off){
    t.dataset.off='1';
    t.setAttribute('fill','none'); t.setAttribute('stroke','none');
    t.setAttribute('pointer-events','all');
  } else {
    delete t.dataset.off;
    t.setAttribute('fill', z.dataset.cover);
    t.setAttribute('stroke', z.dataset.lcol);
    t.removeAttribute('pointer-events');
  }
}
// click -> determine the tile via the GRID (not via the hit area:
// the tabs of the neighbours overlap, then the wrong tile would be hit).
function pzTreffer(z, evt){
  const svg=z.ownerSVGElement, m=z.getScreenCTM();
  if(!svg || !m) return null;
  const p=svg.createSVGPoint(); p.x=evt.clientX; p.y=evt.clientY;
  const q=p.matrixTransform(m.inverse());
  const sp=+z.dataset.cols, ze=+z.dataset.rows;
  const w=+z.dataset.pzw, h=+z.dataset.pzh;
  const c=Math.floor(q.x/(w/sp)), r=Math.floor(q.y/(h/ze));
  if(!(r>=0 && c>=0 && r<ze && c<sp)) return null;
  return z.querySelector('.pz-t[data-r="'+r+'"][data-c="'+c+'"]');
}
function pzGrp(el){                     // the .pz group of ONE puzzle widget
  const o=el&&el.closest && el.closest('g.obj');
  return o && o.querySelector(':scope > .pz');
}
function pzKnoepfe(z){                 // Leistenknoepfe gehoeren zum Objekt-
  const o=z.closest('g.obj');          // frame (siblings of the .pz group)
  return o ? o.querySelectorAll('[data-pzcmd]') : [];
}
function pzStop(z){
  if(z._pzT){ clearInterval(z._pzT); z._pzT=null;
    const b=z.closest('g.obj').querySelector('[data-pzcmd="play"]');
    if(b) b.textContent='▶'; }
}
function pzReset(z){
  pzStop(z);
  z.querySelectorAll('.pz-t').forEach(t=>
    pzSetzen(z, t, t.dataset.rm==='1'));     // the file's initial state
}
function pzCmd(z,cmd){
  if(!z) return;
  if(cmd==='play'){
    if(z._pzT){ pzStop(z); return; }
    const b=z.closest('g.obj').querySelector('[data-pzcmd="play"]');
    if(b) b.textContent='⏸';
    z._pzT=setInterval(()=>{
      const zu=[...z.querySelectorAll('.pz-t')]
                 .filter(t=>t.dataset.off!=='1');
      if(!zu.length){ pzStop(z); return; }
      pzSetzen(z, zu[Math.floor(Math.random()*zu.length)], true);
    }, PZTAKT);
  } else if(cmd==='hide'){ pzReset(z); }
  else if(cmd==='all'){ pzStop(z);
    z.querySelectorAll('.pz-t').forEach(t=>pzSetzen(z,t,true)); }
}
document.addEventListener('click',e=>{
  const b=e.target.closest && e.target.closest('[data-pzcmd]');
  if(b) pzCmd(pzGrp(b), b.dataset.pzcmd);
});
document.addEventListener('change',e=>{
  const g=pzGrp(e.target);
  if(!g) return;
  if(e.target.matches('[data-pzlevel]')){
    g.dataset.level=(e.target.value.match(/\\d+/)||['3'])[0];
    g.dataset.grid='level';            // Levelwechsel: Raster NEU berechnen
    g.removeAttribute('data-weg');      // Kanten/Stuecke neu erzeugen
    pzBauen(g);
  } else if(e.target.matches('[data-pzshape]')){
    g.dataset.shape = e.target.value==='Quadrate' ? 'quadrat' : 'puzzle';
    pzBauen(g);
  }
});

function resetDeck(){
  document.querySelectorAll('g.obj').forEach(o=>{              // Puzzle wieder zu
    const z=o.querySelector(':scope > .pz'); if(z) pzReset(z);
  });
  document.querySelectorAll('.page svg').forEach(svg=>{
    // layers back to their place, state texts to "off"
    svg.querySelectorAll('g.oben > g.obj').forEach(g=>{
      if(g._anker && g._anker.parent) g._anker.parent.insertBefore(g, g._anker.next);
    });
    svg.querySelectorAll('[data-status]').forEach(t=>{
      const box = t.querySelector('.etext'); if(!box) return;
      const w = document.createTreeWalker(box, NodeFilter.SHOW_TEXT);
      let n, letzter=null; while(n=w.nextNode()) letzter=n;
      if(letzter) letzter.nodeValue = 'aus';
    });
    // reset inverting: first switch everything off, then set the start values
    // reset effects to their start state from the XML
    svg.querySelectorAll('g.obj[data-effektstart]').forEach(g=>{
      const an = g.dataset.effektstart === '1';
      if(g.dataset.farben){
        const liste = g.dataset.farben.split(';');
        const i = an ? Math.min(1, liste.length - 1) : 0;
        g.dataset.farbindex = i;
        g.style.color = liste[i];
      } else {
        g.classList.toggle('invertiert', an);
      }
    });
    svg.querySelectorAll('g.ink > *').forEach(n=>n.remove());       // Handschrift weg
    // reset profile colours to the start state
    svg.querySelectorAll('g.obj[data-farben]').forEach(g=>{
      const liste=g.dataset.farben.split(';');
      const i=parseInt(g.dataset.farbstart||'0',10) % liste.length;
      g.dataset.farbindex=i;
      g.style.color=liste[i];
    });
    // reset audio: pause, to the beginning, mark to the beginning
    (svg.querySelectorAll('g.obj[data-audio]').forEach(g=>{
      const el = audioEl(g); if(el){ if(!el.paused) el.pause();
        try{ el.currentTime = 0; }catch(e){} }
      audioNub(g);
    }));
    // ShowHide: everything back to the start state -- visible, except the
    // targets that start hidden per XML (data-shstart="0").
    svg.querySelectorAll('g.versteckt').forEach(g=>g.classList.remove('versteckt'));
    svg.querySelectorAll('g.obj[data-shstart]').forEach(g=>
      g.classList.toggle('versteckt', g.dataset.shstart === '0'));
    // switchable Brightness/Contrast: start state from the XML
    svg.querySelectorAll('g.obj[data-bc]').forEach(g=>
      bcSetzen(g, g.dataset.bcstart === '1'));
    // z level: objects moved by dragging go back to their original place in the
    // stacking. BEFORE removing the clones, because a node remembered as a
    // successor would otherwise already be gone.
    svg.querySelectorAll(':scope > g.obj[data-z]').forEach(g=>{
      if(g._zAnker && g._zAnker.parent){
        g._zAnker.parent.insertBefore(g, g._zAnker.el);
        g._zAnker = null;
      }
    });
    svg.querySelectorAll('g.obj[data-clone]').forEach(c=>c.remove());
    // self-drawn shapes (StraightLine/SquareShape/CircleShape) and fills
    // belong to the working state, not to the file: away with them.
    svg.querySelectorAll('g.obj[data-neu]').forEach(c=>c.remove());
    ueberWeg(svg);                       // Taschenlampe/Vorhang (v0.83)
    svg.querySelectorAll('[data-gefuellt]').forEach(n=>{
      if(n.dataset.fillAlt) n.setAttribute('fill', n.dataset.fillAlt);
      else n.removeAttribute('fill');
      delete n.dataset.gefuellt; delete n.dataset.fillAlt;
    });
    svg.querySelectorAll(':scope > g.obj').forEach(g=>{
      if(!g.dataset.t0) return;
      g.setAttribute('transform', g.dataset.t0);
      const m = g.dataset.t0.match(/translate\\(([-0-9.]+),([-0-9.]+)\\)/);
      if(m){ g.dataset.x=m[1]; g.dataset.y=m[2]; }
    });
  });
}

// ------------------------------------------------------------------ Navigation
const pages=[...document.querySelectorAll('.page')]; let idx=0;
// notes are meant for the teacher and not part of the presentation.
function updateNotes(){
  const an = document.body.classList.contains('zeige-notizen');
  document.querySelectorAll('.notizen').forEach(n=>{
    const aktiv = +n.dataset.page === idx+1;
    n.hidden = !(an && aktiv);
  });
}
// marks the button of the OPEN page in the sidebar (one source for
// page changes via click, arrow keys and reset).
// tool buttons matching the PAGE (the icons below
// must be shown matching the page, not the file").
// Every button carries data-seiten="1,2,3"; everything else is hidden.
function navSeiten(){
  const nr = String(idx+1);
  const knoepfe = [...document.querySelectorAll('#nav button[data-seiten]')];
  knoepfe.forEach(b=>{
    b.hidden = (b.dataset.seiten||'').split(',').indexOf(nr) < 0;
  });
  // If the active mode is not available on this page -> presentation.
  if(modus==='pen' || modus==='dist' || modus==='erase' || modus==='read'){
    const passt = knoepfe.some(b=>!b.hidden && b.dataset.cmd===modus);
    if(!passt) setModus('play');
  }
  // word bank belongs to the page -- close it on a page change.
  if(wb && !wb.hidden && wb.dataset.seite !== nr) wbSchliessen();
}

function navMark(){
  document.querySelectorAll('#nav button[data-goto]').forEach(b=>{
    b.classList.toggle('aktiv', +b.dataset.goto === idx+1);
  });
}
// AutoPlay="true" from the XML: start when the page opens, stop when
// leaving. Without AutoPlay nothing happens -- the click decides.
function audioSeite(n){
  pages.forEach((p,k)=>p.querySelectorAll('g.obj[data-autoplay="1"]').forEach(g=>{
    const el = audioEl(g); if(!el) return;
    if(k===n){
      try{ el.currentTime = 0; }catch(e){}
      const pr = el.play(); if(pr && pr.catch) pr.catch(()=>{});
    } else if(!el.paused){ el.pause(); }
  }));
}
// re-arm path animations (FollowPathAnimation) of a page.
// background: SMIL only starts when the SVG is
// has been RENDERED. A page that was `display:none` while loading (all
// but the open one) never gets its `begin="0s"` animation -- when
// switching back the object stands still, and only a click (which moves the object
// in the DOM via `nachVorn()`) starts it again. Therefore on
// set them again on page change.
function bahnStarten(svg){
  if(!svg) return;
  try{ if(svg.animationsPaused && svg.animationsPaused()) svg.unpauseAnimations(); }catch(e){}
  svg.querySelectorAll('animateMotion[data-bahn="1"]').forEach(a=>{
    const g = a.closest ? a.closest('g.obj') : null;
    if(!g || !g.parentNode) return;
    // briefly detach and re-attach: the same operation as a click on the
    // object (there `nachVorn()` moves the group in the DOM) -- and exactly that
    // brings the SMIL animation in a newly visible SVG back into
    // running (it has to be clicked). `beginElement()`
    // would be wrong: it puts a NEW interval start on the current
    // document time, which shifts the existing timing.
    const p = g.parentNode, nxt = g.nextSibling;
    p.removeChild(g); p.insertBefore(g, nxt);
  });
}
function show(n){
  idx=Math.max(0,Math.min(pages.length-1,n));
  pages.forEach((p,k)=>p.classList.toggle('active',k===idx));
  window.scrollTo(0,0); updateNotes(); navMark(); navSeiten(); audioSeite(idx);
  bahnStarten(pages[idx] && pages[idx].querySelector('svg'));}
// The bar height is measured, not assumed: on touch devices it is taller than
// the 56 px the stylesheet uses as a fallback, and the page must use exactly
// the remaining height or a scrollbar appears.
(function messeLeiste(){
  const setz=()=>{ const n=document.getElementById('nav');
    if(n) document.documentElement.style.setProperty('--navh', n.offsetHeight+'px'); };
  setz(); addEventListener('resize', setz); addEventListener('orientationchange', setz);
})();
// On opening, IMMEDIATELY the single-page view on page 1:
// the file appeared as a continuous document, all pages one below the other --
// only a click on the page number switched over; before that the page is also
// not scaled to fill the screen).
show(0);
// After a tab switch (screen off/on, another tab) the SMIL clock can
// stand still just like after a page change -- then re-arm as well.
document.addEventListener('visibilitychange', ()=>{
  if(!document.hidden) bahnStarten(pages[idx] && pages[idx].querySelector('svg'));
});
const NAVEL=document.getElementById('nav'); if(NAVEL) NAVEL.addEventListener('click',e=>{
  const b=e.target.closest('button'); if(!b) return;
  if(b.dataset.goto) show(+b.dataset.goto-1);
  if(b.dataset.cmd==='reset') resetDeck();
  if(b.dataset.cmd==='freeze'){ document.body.classList.toggle('frozen');
    b.textContent = document.body.classList.contains('frozen')
      ? i18n('entsperren') : i18n('sperren'); }
  if(b.dataset.cmd==='notes'){ document.body.classList.toggle('zeige-notizen'); updateNotes(); }
  if(b.dataset.cmd==='erase'){ setModus(modus==='erase' ? 'play' : 'erase'); }
  if(b.dataset.cmd==='pen'){ setModus(modus==='pen' ? 'play' : 'pen'); }
  if(b.dataset.cmd==='dist'){ setModus(modus==='dist' ? 'play' : 'dist'); }
  // read with me is a LATCHING button: a second click
  // switches it off -- just as another mouse tool (pen) replaces it.
  if(b.dataset.cmd==='read'){ setModus(modus==='read' ? 'play' : 'read'); }
  if(b.dataset.cmd==='wortbank'){ (wb && wb.hidden) ? wbOeffnen() : wbSchliessen(); }
  if(b.dataset.cmd==='play'){ setModus('play'); }
  if(b.dataset.cmd==='full') document.documentElement.requestFullscreen();
});
  // ---------------------------------------------------------------- Verlauf
  // undo/redo: snapshot of the page before every change. What is saved is the
  // whole SVG -- simple and complete. Therefore it is saved only after a real
  // change, not on every tap in presentation mode (with
  // files holding 1000 text boxes that would be slow).
  const verlauf = new WeakMap();          // svg -> {stapel:[html], pos}
  const VERLAUF_MAX = 40;
  function verlaufInit(svg){
    if(!svg || verlauf.has(svg)) return;
    verlauf.set(svg, {stapel: [svg.innerHTML], pos: 0});
  }
  function merk(svg){
    if(!svg) return;
    const v = verlauf.get(svg);
    if(!v){ verlaufInit(svg); return; }
    const jetzt = svg.innerHTML;
    if(jetzt === v.stapel[v.pos]) return;
    v.stapel = v.stapel.slice(0, v.pos + 1);
    v.stapel.push(jetzt);
    if(v.stapel.length > VERLAUF_MAX) v.stapel.shift();
    v.pos = v.stapel.length - 1;
  }
  function verlaufStellen(svg, html){
    svg.innerHTML = html;
    // states that hung on individual elements are gone with that.
    UEBER.delete(svg); ink.delete(svg); spotZug.delete(svg); vorZug.delete(svg);
    formZug.delete(svg); winkelZug.delete(svg); distZug.delete(svg);
    drag.delete(svg); trag.delete(svg); seek.delete(svg);
    svg._aktiv = null;
    if(modus === 'spotlight' || modus === 'vorhang') setModus('play');
  }
  function zurueck(svg){
    const v = svg && verlauf.get(svg);
    if(!v || v.pos <= 0) return;
    v.pos--;
    verlaufStellen(svg, v.stapel[v.pos]);
  }
  function vor(svg){
    const v = svg && verlauf.get(svg);
    if(!v || v.pos >= v.stapel.length - 1) return;
    v.pos++;
    verlaufStellen(svg, v.stapel[v.pos]);
  }


// AddPage: append an empty page (size of the current page), into which
// hook in page management, add page numbers to the bar:
// (only from two pages on) and jump there.
function seiteNeu(){
  const alt = pages[idx] || pages[0];
  if(!alt) return;
  const svgAlt = alt.querySelector('svg');
  const vb = (svgAlt && svgAlt.viewBox && svgAlt.viewBox.baseVal) || {width:1024, height:576};
  const W = vb.width || 1024, H = vb.height || 576;
  const NS = 'http://www.w3.org/2000/svg';
  const sec = document.createElement('section');
  sec.className = 'page';
  sec.dataset.page = String(pages.length + 1);
  sec.dataset.faktor = '1';
  sec.dataset.einheit = '';
  const sv = document.createElementNS(NS, 'svg');
  sv.setAttribute('viewBox', '0 0 ' + W + ' ' + H);
  sv.setAttribute('style', 'aspect-ratio:' + W + '/' + H);
  const fl = document.createElementNS(NS, 'rect');
  fl.setAttribute('class', 'pflaeche');
  fl.setAttribute('x', '0'); fl.setAttribute('y', '0');
  fl.setAttribute('width', String(W)); fl.setAttribute('height', String(H));
  fl.setAttribute('fill', '#ffffff');
  const obenE = document.createElementNS(NS, 'g'); obenE.setAttribute('class', 'oben');
  const inkE = document.createElementNS(NS, 'g'); inkE.setAttribute('class', 'ink');
  sv.appendChild(fl); sv.appendChild(obenE); sv.appendChild(inkE);
  sec.appendChild(sv);
  alt.parentNode.appendChild(sec);
  pages.push(sec);
  const nav = document.getElementById('nav');
  if(nav){
    const zahlen = [].slice.call(nav.querySelectorAll('[data-goto]'));
    if(!zahlen.length){
      // single-page file: page numbers now come into being for ALL pages
      const erste = nav.firstChild;
      pages.forEach((p, i)=>{
        const b = document.createElement('button');
        b.dataset.goto = String(i + 1);
        b.textContent = String(i + 1);
        nav.insertBefore(b, erste);
      });
    } else {
      const b = document.createElement('button');
      b.dataset.goto = String(pages.length);
      b.textContent = String(pages.length);
      const letzte = zahlen[zahlen.length - 1];
      letzte.parentNode.insertBefore(b, letzte.nextSibling);
    }
  }
  verlaufInit(sv);
  show(pages.length - 1);
  navMark();
}

// save the start state of every page for undo/redo
document.querySelectorAll('.page svg').forEach(verlaufInit);

addEventListener('keydown',e=>{
  if(e.key==='ArrowRight'||e.key==='PageDown') show(idx+1);
  if(e.key==='ArrowLeft'||e.key==='PageUp') show(idx-1);
  if(e.key==='l') document.body.classList.toggle('frozen');
  if(e.key==='e') setModus(modus==='erase' ? 'play' : 'erase');
  if(e.key==='f') document.documentElement.requestFullscreen();
  if(e.key==='n'){ document.body.classList.toggle('zeige-notizen'); updateNotes(); }
  if(e.key==='Escape'){
    // Close the overlay first, otherwise
    // step back the page view as before.
    if(modus==='spotlight'||modus==='vorhang'){ setModus('play'); return; }
  }
});

/* ---------- Matching pairs (matching_pair) -------------------------- */
const MP_I18N={
 de:{mp_title:'Passende Paare',mp_ready:'Fertiges Spiel',mp_own:'Eigenes Spiel anlegen',
     mp_hint:'Trage bis zu 12 Paare ein: vor jedem Spiel werden 6 davon gezogen.',
     mp_pair:'Paar {0}',mp_title_ph:'Titel des Spiels',
     mp_great:'Gut gemacht!',mp_partial:'Nicht schlecht!',mp_again:'Versuch es noch einmal',
     mp_done:'Das Spiel ist zu Ende',mp_done_time:'Du hast das Spiel in {0} beendet',
     mp_found:'Du hast {0} Paare gefunden',mp_none:'Diesmal war noch kein Paar dabei',
     mp_help:'Klicke zwei Karten an. Passen sie zusammen, bleiben sie offen. Finde alle Paare!',
     mp_none_ready:'Keine fertigen Spiele in dieser Datei',
     mp_tip_menu:'Anderes Spiel',mp_tip_edit:'Eigenes Spiel anlegen',
     mp_tip_look:'Lösung ansehen',mp_tip_again:'Noch einmal spielen',
     mp_tip_start:'Uhr starten',mp_tip_stop:'Uhr anhalten',mp_tip_hint:'Hilfe',
     mp_tip_back:'Zurück',mp_tip_next:'Weiter',mp_tip_prev:'Zurück',
     mp_tip_startgame:'Spiel starten',mp_ok:'OK'},
 en:{mp_title:'Matching Pairs',mp_ready:'Ready-made game',mp_own:'Create your own game',
     mp_hint:'Enter up to 12 pairs: 6 of them are drawn before every game.',
     mp_pair:'Pair {0}',mp_title_ph:'Name of the game',
     mp_great:'Well done!',mp_partial:'Not bad!',mp_again:'Try again',
     mp_done:'The game is over',mp_done_time:'You finished the game in {0}',
     mp_found:'You found {0} pairs',mp_none:'No pair this time',
     mp_help:'Click two cards. If they match, they stay open. Find all pairs!',
     mp_none_ready:'No ready-made games in this file',
     mp_tip_menu:'Another game',mp_tip_edit:'Create your own game',
     mp_tip_look:'Show the solution',mp_tip_again:'Play again',
     mp_tip_start:'Start the timer',mp_tip_stop:'Stop the timer',mp_tip_hint:'Help',
     mp_tip_back:'Back',mp_tip_next:'Next',mp_tip_prev:'Previous',
     mp_tip_startgame:'Start the game',mp_ok:'OK'},
 fr:{mp_title:'Les paires',mp_ready:'Jeu prêt',mp_own:'Créer un jeu',
     mp_hint:'Saisis jusqu’à 12 paires : 6 sont tirées avant chaque partie.',
     mp_pair:'Paire {0}',mp_title_ph:'Titre du jeu',
     mp_great:'Bravo !',mp_partial:'Pas mal !',mp_again:'Réessaie',
     mp_done:'Le jeu est terminé',mp_done_time:'Tu as terminé le jeu en {0}',
     mp_found:'Tu as trouvé {0} paires',mp_none:'Aucune paire cette fois',
     mp_help:'Clique sur deux cartes. Si elles vont ensemble, elles restent ouvertes. Trouve toutes les paires !',
     mp_none_ready:'Aucun jeu prêt dans ce fichier',
     mp_tip_menu:'Autre jeu',mp_tip_edit:'Créer un jeu',
     mp_tip_look:'Voir la solution',mp_tip_again:'Rejouer',
     mp_tip_start:'Démarrer le chrono',mp_tip_stop:'Arrêter le chrono',
     mp_tip_hint:'Aide',mp_tip_back:'Retour',mp_tip_next:'Suivant',
     mp_tip_prev:'Précédent',mp_tip_startgame:'Commencer le jeu',mp_ok:'OK'},
 es:{mp_title:'Parejas',mp_ready:'Juego preparado',mp_own:'Crear mi propio juego',
     mp_hint:'Escribe hasta 12 parejas: en cada partida se sacan 6.',
     mp_pair:'Pareja {0}',mp_title_ph:'Título del juego',
     mp_great:'¡Bien hecho!',mp_partial:'¡No está mal!',mp_again:'Inténtalo otra vez',
     mp_done:'El juego ha terminado',mp_done_time:'Has terminado el juego en {0}',
     mp_found:'Has encontrado {0} parejas',mp_none:'Esta vez ninguna pareja',
     mp_help:'Pulsa dos cartas. Si van juntas, se quedan abiertas. ¡Encuentra todas las parejas!',
     mp_none_ready:'No hay juegos preparados en este archivo',
     mp_tip_menu:'Otro juego',mp_tip_edit:'Crear mi propio juego',
     mp_tip_look:'Ver la solución',mp_tip_again:'Jugar otra vez',
     mp_tip_start:'Arrancar el reloj',mp_tip_stop:'Parar el reloj',
     mp_tip_hint:'Ayuda',mp_tip_back:'Atrás',mp_tip_next:'Siguiente',
     mp_tip_prev:'Anterior',mp_tip_startgame:'Empezar el juego',mp_ok:'OK'}
};
Object.keys(MP_I18N).forEach(k=>{ if(I18N[k]) Object.assign(I18N[k],MP_I18N[k]); });
function mpW(k){ const t=I18N[uiSprache]||I18N.en; return (t&&t[k])||k; }
function mpF(k,a,b){
  let s=String(mpW(k));
  if(a!==undefined) s=s.replace('{0}',a);
  if(b!==undefined) s=s.replace('{1}',b);
  return s;
}
function mpEsc(s){
  return String(s===undefined||s===null?'':s).replace(/&/g,'&amp;')
    .replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');
}
function mpJester(){
  return '<svg viewBox="0 0 48 48" xmlns="http://www.w3.org/2000/svg" aria-hidden="true">'
   +'<path d="M22 20 L5 9 L15 27 Z" fill="#2E6EA6"/>'
   +'<path d="M22 20 L26 3 L33 18 Z" fill="#3B7FBC"/>'
   +'<path d="M22 20 L43 11 L33 27 Z" fill="#2E6EA6"/>'
   +'<circle cx="5" cy="9" r="2.2" fill="#F2C230"/>'
   +'<circle cx="26" cy="3" r="2.2" fill="#F2C230"/>'
   +'<circle cx="43" cy="11" r="2.2" fill="#F2C230"/>'
   +'<circle cx="24" cy="33" r="10.5" fill="#F2C230"/>'
   +'<circle cx="20" cy="31" r="1.6" fill="#1B3E56"/>'
   +'<circle cx="28" cy="31" r="1.6" fill="#1B3E56"/>'
   +'<path d="M19 36 Q24 41 29 36" fill="none" stroke="#1B3E56" '
   +'stroke-width="2" stroke-linecap="round"/></svg>';
}
function mpIco(k){
  const h='<svg viewBox="0 0 34 20" xmlns="http://www.w3.org/2000/svg" aria-hidden="true">';
  if(k==='prev') return h+'<path d="M21 3 L8 10 L21 17 Z" fill="#F2C230"/></svg>';
  if(k==='next') return h+'<path d="M13 3 L26 10 L13 17 Z" fill="#F2C230"/></svg>';
  if(k==='menu') return h+'<path d="M3 6 H16 V8 H3 Z M3 12 H16 V14 H3 Z" fill="#D2403F"/>'
    +'<path d="M24 3 L12 10 L24 17 Z" fill="#F2C230"/></svg>';
  if(k==='check') return h+'<path d="M5 4.5 L13 12.5 M13 4.5 L5 12.5" '
    +'stroke="#D2403F" stroke-width="3.4" stroke-linecap="round" fill="none"/>'
    +'<path d="M15.5 12.5 L21 17 L31 3.5" stroke="#F2C230" stroke-width="3.8" '
    +'stroke-linecap="round" stroke-linejoin="round" fill="none"/></svg>';
  if(k==='gear') return h+'<path fill-rule="evenodd" fill="#F2C230" d="'
    +'M22.77,8.35 L25.49,8.65 L25.49,11.35 L22.77,11.65 L22.25,12.91 '
    +'L23.96,15.05 L22.05,16.96 L19.91,15.25 L18.65,15.77 L18.35,18.49 '
    +'L15.65,18.49 L15.35,15.77 L14.09,15.25 L11.95,16.96 L10.04,15.05 '
    +'L11.75,12.91 L11.23,11.65 L8.51,11.35 L8.51,8.65 L11.23,8.35 '
    +'L11.75,7.09 L10.04,4.95 L11.95,3.04 L14.09,4.75 L15.35,4.23 '
    +'L15.65,1.51 L18.35,1.51 L18.65,4.23 L19.91,4.75 L22.05,3.04 '
    +'L23.96,4.95 L22.25,7.09 Z '
    +'M19.90,10.00 A2.90,2.90 0 1 0 14.10,10.00 A2.90,2.90 0 1 0 19.90,10.00 Z"/>'
    +'</svg>';
  if(k==='look') return h+'<circle cx="13" cy="8.5" r="5" fill="none" stroke="#8FC4EA" stroke-width="2.2"/>'
    +'<path d="M17 12.5 L23 17.5" stroke="#8FC4EA" stroke-width="2.6" stroke-linecap="round"/>'
    +'<path d="M24 5 L27 8 L31 3" stroke="#F2C230" stroke-width="2.2" fill="none" '
    +'stroke-linecap="round" stroke-linejoin="round"/></svg>';
  if(k==='info') return h+'<circle cx="17" cy="4.4" r="2.6" fill="#F2C230"/>'
    +'<rect x="15.1" y="8" width="3.8" height="9.8" fill="#F2C230"/>'
    +'<rect x="13.6" y="8" width="5.3" height="1.7" fill="#F2C230"/>'
    +'<rect x="12.4" y="16.3" width="8.6" height="1.8" fill="#F2C230"/></svg>';
  if(k==='again') return h+'<path d="M23 5 A8 8 0 1 0 25.5 12" fill="none" '
    +'stroke="#F2C230" stroke-width="3" stroke-linecap="round"/>'
    +'<path d="M20 1.5 L25.5 5.5 L20.5 8.5 Z" fill="#F2C230"/></svg>';
  return h+'</svg>';
}
let MP_MENU=null;
function mpMenuData(){
  if(MP_MENU) return MP_MENU;
  const el=document.getElementById('mp-menu');
  try{ MP_MENU=el?JSON.parse(el.textContent):{}; }catch(e){ MP_MENU={}; }
  return MP_MENU;
}
function mpGames(g){
  const bib=mpMenuData()[g.dataset.mpBib||'']||{};
  const k=Object.keys(bib);
  if(!k.length) return [];
  const nav=(UI_LANG_FIXED||navigator.language||'en').toLowerCase();
  const ex=nav.replace('-','_'), sprache=nav.split('-')[0];
  const find=f=>k.find(x=>f(x.toLowerCase()));
  const wahl=find(x=>x===ex)||find(x=>x.startsWith(sprache+'_'))
     ||find(x=>x.startsWith(sprache))||find(x=>x.startsWith('en_gb'))
     ||find(x=>x.startsWith('en'))||k[0];
  return bib[wahl]||[];
}
function mpOwnPairs(d){
  const pairs=[];
  mpSlots(d).forEach(p=>{ if(p[0]&&p[1]) pairs.push([{t:p[0]},{t:p[1]}]); });
  return pairs;
}
function mpD(g){
  if(g._mp) return g._mp;
  let d={};
  try{ d=JSON.parse(g.dataset.mpData||'{}'); }catch(e){ d={}; }
  d.st={screen:d.start==='game'?'game':'start',cards:[],found:0,busy:false,
        title:'',src:null,endInfo:null,help:false,tiles:[],
        timer:{sec:0,on:false,id:null,ran:false},
        edit:{page:0,slots:[]}};
  g._mp=d;
  return d;
}
function mpClock(s){
  s=Math.max(0,Math.round(s));
  const m=Math.floor(s/60), r=s%60;
  return (m<10?'0':'')+m+':'+(r<10?'0':'')+r;
}
function mpSlots(d){
  const e=d.st.edit;
  if(!e.slots.length){
    const src=d.pairs||[];
    for(let i=0;i<12;i++){
      const p=src[i]||[];
      e.slots.push([(p[0]&&p[0].t)||'',
                    (p[1]&&p[1].t)||((p[0]&&p[0].i)||'')]);
    }
  }
  return e.slots;
}
function mpTimerStop(st){
  if(st.timer.id){ clearInterval(st.timer.id); st.timer.id=null; }
  st.timer.on=false;
}
function mpTimerGo(g){
  const st=mpD(g).st, t=st.timer;
  if(t.on){ mpTimerStop(st); mpRender(g); return; }
  t.on=true; t.ran=true;
  t.id=setInterval(()=>{
    t.sec++;
    const el=g.querySelector('[data-mp-clock]');
    if(el) el.textContent=mpClock(t.sec);
  },1000);
  mpRender(g);
}
function mpPlay(g,pairs,title,kind){
  const d=mpD(g), st=d.st;
  const max=(kind==='ready')?8:(d.max||6);
  const n=Math.min(max,pairs.length);
  const pool=pairs.slice(), cards=[];
  for(let i=pool.length-1;i>0;i--){
    const j=Math.floor(Math.random()*(i+1)), t=pool[i]; pool[i]=pool[j]; pool[j]=t;
  }
  pool.slice(0,n).forEach((pr,k)=>{
    cards.push({s:pr[0],p:k}); cards.push({s:pr[1],p:k});
  });
  for(let i=cards.length-1;i>0;i--){
    const j=Math.floor(Math.random()*(i+1)), t=cards[i]; cards[i]=cards[j]; cards[j]=t;
  }
  cards.forEach(c=>{ c.open=false; c.done=false; });
  mpTimerStop(st);
  st.timer.sec=0; st.timer.ran=false;
  st.cards=cards; st.found=0; st.busy=false; st.help=false;
  st.title=title||''; st.src={pairs:pairs,title:title||'',kind:kind||''};
  st.screen='game'; st.endInfo=null;
  mpRender(g);
}
function mpNumber(n){
  const d=String(n), w=12+42*(d.length-1)+72;
  let out='<svg viewBox="0 0 '+w+' 100" xmlns="http://www.w3.org/2000/svg">';
  for(let i=0;i<d.length;i++){
    out+='<g transform="translate('+(12+42*i)+' 10) scale(0.8)">'
      +'<path d="'+(DI_ZIFFERN[d[i]]||'')+'" fill="none" stroke="#1B1B1B" '
      +'stroke-width="15" stroke-linecap="round" stroke-linejoin="round"/>';
    if(d[i]==='7' && uiSprache==='de')
      out+='<path d="'+DI_QUER+'" fill="none" stroke="#1B1B1B" '
        +'stroke-width="15" stroke-linecap="round"/>';
    out+='</g>';
  }
  return out+'</svg>';
}
function mpSideHtml(s){
  if(!s) return '';
  if(s.s!==undefined) return '<span class="mp-pic">'+s.s+'</span>';
  if(s.n!==undefined) return '<span class="mp-pic">'+mpNumber(s.n)+'</span>';
  if(s.e!==undefined) return '<span class="mp-emoji">'+s.e+'</span>';
  if(s.t!==undefined) return mpEsc(s.t);
  return '<span class="mp-pic mp-noimg"></span>';
}
function mpFlip(g,i){
  const d=mpD(g), st=d.st, c=st.cards[i];
  if(!c||c.done||c.open||st.busy) return;
  const open=[];
  st.cards.forEach((x,k)=>{ if(x.open&&!x.done) open.push(k); });
  if(open.length>=2) return;
  const el=g.querySelector('[data-mp-card="'+i+'"]');
  const apply=()=>{
    c.open=true;
    if(open.length===1){
      const a=st.cards[open[0]];
      if(a.p===c.p){
        a.done=true; c.done=true; st.found++;
      } else {
        st.busy=true;
        setTimeout(()=>{ a.open=false; c.open=false; st.busy=false; mpRender(g); },1000);
      }
    }
    mpRender(g);
    if(st.cards.length && st.cards.every(x=>x.done))
      setTimeout(()=>mpEnd(g,true),700);
  };
  if(el){ el.classList.add('mp-mid'); setTimeout(apply,140); } else apply();
}
function mpEnd(g,success){
  const d=mpD(g), st=d.st;
  const total=st.cards.length?st.cards.length/2:0;
  mpTimerStop(st);
  st.endInfo={found:st.found,total:total,ok:!!success&&st.found>=total,
              ran:st.timer.ran,sec:st.timer.sec};
  st.screen='end'; st.help=false;
  mpRender(g);
}
function mpTiles(g){
  const d=mpD(g), st=d.st;
  const all=mpGames(g);
  const list=[];
  all.forEach((gm)=>{
    if(!gm.pairs||gm.pairs.length<2) return;
    list.push(gm);
  });
  st.tiles=list;
  return list;
}
function mpRender(g){
  const d=mpD(g), st=d.st;
  const win=g.querySelector('.mp-win');
  if(!win) return;
  const jester='<div class="mp-jester">'+mpJester()+'</div>';
  const foot=arr=>'<div class="mp-foot">'+arr.join('')+'</div>';
  const fb=(cmd,ico,tip,extra)=>'<button class="mp-fbtn" data-mp-cmd="'+cmd+'" title="'
    +mpEsc(tip||'')+'"'+(extra||'')+'>'+mpIco(ico)+'</button>';
  const pg=n=>'<span class="mp-pg">'+n+'</span>';
  let h='';
  if(st.screen==='start'){
    h='<div class="mp-stage"><div class="mp-jart">'+mpJester()+'</div>'
      +'<div class="mp-big">'+mpEsc(mpW('mp_title'))+'</div></div>'
      +foot([fb('help','info',mpW('mp_tip_hint')),fb('gomenu','next','')]);
  } else if(st.screen==='menu'){
    h='<div class="mp-stage">'
      +'<button class="mp-menu-btn" data-mp-cmd="gopick">'+mpEsc(mpW('mp_ready'))+'</button>'
      +'<button class="mp-menu-btn" data-mp-cmd="goedit">'+mpEsc(mpW('mp_own'))+'</button>'
      +'</div>'+foot([fb('gostart','prev','')]);
  } else if(st.screen==='pick'){
    const list=mpTiles(g), per=6;
    const pages=Math.max(1,Math.ceil(list.length/per));
    if(st.pickPage===undefined||st.pickPage>=pages) st.pickPage=0;
    if(st.pickSel===undefined||st.pickSel<0||st.pickSel>=list.length) st.pickSel=-1;
    let tiles='';
    if(!list.length){
      tiles='<div class="mp-none">'+mpEsc(mpW('mp_none_ready'))+'</div>';
    } else {
      const from=st.pickPage*per;
      tiles='<div class="mp-tiles">';
      list.slice(from,from+per).forEach((gm,k)=>{
        const i=from+k;
        tiles+='<div class="mp-tile'+(i===st.pickSel?' on':'')+'" data-mp-tile="'+i+'">'
          +mpEsc(gm.name)+'</div>';
      });
      tiles+='</div>';
    }
    h='<div class="mp-stage mp-ungs">'
      +'<button class="mp-side mp-side-l" data-mp-cmd="pickprev" title="'+mpEsc(mpW('mp_tip_prev'))+'"'
      +(st.pickPage>0?'':' disabled')+'>'+mpIco('prev')+'</button>'
      +tiles
      +'<button class="mp-side mp-side-r" data-mp-cmd="picknext" title="'+mpEsc(mpW('mp_tip_next'))+'"'
      +(st.pickPage<pages-1?'':' disabled')+'>'+mpIco('next')+'</button>'
      +'</div>'
      +foot([fb('gomenu','prev',mpW('mp_tip_back')),
             fb('pickstart','next',mpW('mp_tip_startgame'),st.pickSel>=0?'':' disabled')]);
  } else if(st.screen==='edit'){
    const slots=mpSlots(d), page=st.edit.page, von=page*6;
    let pairs='<div class="mp-epairs">';
    for(let k=0;k<6;k++){
      const i=von+k, p=slots[i];
      pairs+='<div class="mp-epair"><b>'+mpEsc(mpF('mp_pair',i+1))+'</b>'
        +'<input data-mp-in="'+i+':0" value="'+mpEsc(p[0])+'">'
        +'<input data-mp-in="'+i+':1" value="'+mpEsc(p[1])+'"></div>';
    }
    pairs+='</div>';
    h='<div class="mp-edit">'
      +'<input class="mp-etitle" data-mp-etitle placeholder="'+mpEsc(mpW('mp_title_ph'))+'" value="'
      +mpEsc(st.ownTitle||d.own||'')+'">'
      +'<p class="mp-ehint">'+mpEsc(mpW('mp_hint'))+'</p>'
      +pairs
      +'<div class="mp-dots"><span class="mp-dot'+(page===0?' on':'')+'" data-mp-dot="0"></span>'
      +'<span class="mp-dot'+(page===1?' on':'')+'" data-mp-dot="1"></span></div>'
      +'</div>'
      +foot([fb('epg-','prev',mpW('mp_tip_back')),
             fb('epg+','next',mpW(page===1?'mp_tip_startgame':'mp_tip_next'),
                page===1&&mpOwnPairs(d).length<2?' disabled':'')]);
  } else if(st.screen==='game'||st.screen==='show'){
    const cards=st.cards, n=cards.length, cols=n>12?4:4;
    const rows=Math.max(1,Math.ceil(n/cols));
    const show=(st.screen==='show');
    const t=st.timer;
    h='<div class="mp-head"><button class="mp-time" data-mp-cmd="timer" title="'
      +mpEsc(mpW(t.on?'mp_tip_stop':'mp_tip_start'))+'"><span class="mp-ring">'
      +(t.on?'&#9612;&#9612;':'&#9654;')+'</span><span data-mp-clock>'+mpClock(t.sec)+'</span></button>'
      +'<div class="mp-htitle">'+mpEsc(st.title||'')+'</div></div>';
    h+='<div class="mp-stage mp-ungs"><div class="mp-grid" style="grid-template-columns:repeat('
      +cols+',1fr);grid-template-rows:repeat('+rows+',1fr)">';
    cards.forEach((c,i)=>{
      if(show||c.open||c.done){
        h+='<div class="mp-card mp-face'+(c.done?' mp-done':'')+'" data-mp-card="'+i+'">'
          +mpSideHtml(c.s)+'</div>';
      } else {
        h+='<div class="mp-card mp-back" data-mp-card="'+i+'">'+mpJester()+'</div>';
      }
    });
    h+='</div></div>';
    if(show){
      h+=foot([fb('gomenu','menu',mpW('mp_tip_menu')),
               fb('goedit','gear',mpW('mp_tip_edit')),
               fb('fromshow','check',mpW('mp_tip_look')),
               fb('again','again',mpW('mp_tip_again'))]);
    } else {
      h+=foot([fb('gomenu','prev',mpW('mp_tip_back')),
               fb('help','info',mpW('mp_tip_hint')),
               fb('end','check','')]);
    }
  } else if(st.screen==='end'){
    const e=st.endInfo||{found:0,total:0,ok:false,ran:false,sec:0};
    let title, text;
    if(e.ok){
      title=mpW('mp_great');
      text=e.ran?mpF('mp_done_time',mpClock(e.sec)):mpW('mp_done');
    } else if(e.found>0){
      title=mpW('mp_partial');
      text=mpF('mp_found',e.found);
      if(e.ran) text+=' &middot; '+mpClock(e.sec);
    } else {
      title=mpW('mp_again'); text=mpW('mp_none');
    }
    h='<div class="mp-stage mp-ungs"><div class="mp-end"><h2>'+mpEsc(title)
      +'</h2><p>'+text+'</p></div></div>'
      +foot([fb('gomenu','menu',mpW('mp_tip_menu')),
             fb('goedit','gear',mpW('mp_tip_edit')),
             fb('look','look',mpW('mp_tip_look')),
             fb('again','again',mpW('mp_tip_again'))]);
  }
  if(st.help){
    h+='<div class="mp-help"><div>'+mpEsc(mpW('mp_help'))+'</div>'
     +'<button class="mp-okbtn" data-mp-cmd="closehelp">'+mpEsc(mpW('mp_ok'))+'</button></div>';
  }
  win.innerHTML=h+jester;
}
function mpCmd(g,cmd){
  const d=mpD(g), st=d.st;
  if(cmd==='gomenu'){ mpTimerStop(st); st.screen='menu'; mpRender(g); }
  else if(cmd==='gostart'){ mpTimerStop(st); st.screen='start'; mpRender(g); }
  else if(cmd==='gopick'){ st.pickSel=-1; st.screen='pick'; mpRender(g); }
  else if(cmd==='pickstart'){
    const gm=st.tiles[st.pickSel];
    if(gm&&gm.pairs&&gm.pairs.length) mpPlay(g,gm.pairs,gm.name,'ready');
  }
  else if(cmd==='goedit'){ mpTimerStop(st); st.screen='edit'; mpSlots(d); mpRender(g); }
  else if(cmd==='pickprev'){ if(st.pickPage>0){ st.pickPage--; mpRender(g); } }
  else if(cmd==='picknext'){
    const pages=Math.max(1,Math.ceil(mpTiles(g).length/6));
    if(st.pickPage<pages-1){ st.pickPage++; mpRender(g); }
  }
  else if(cmd==='epg-'){
    if(st.edit.page>0){ st.edit.page--; mpRender(g); }
    else { st.screen='menu'; mpRender(g); }
  }
  else if(cmd==='epg+'){
    if(st.edit.page<1){ st.edit.page++; mpRender(g); }
    else{ const pairs=mpOwnPairs(d);
          if(pairs.length>=2) mpPlay(g,pairs,st.ownTitle||d.own||'','custom'); }
  }
  else if(cmd==='eplay'){
    const pairs=mpOwnPairs(d);
    if(pairs.length>=2) mpPlay(g,pairs,st.ownTitle||d.own||'','custom');
  }
  else if(cmd==='timer'){ mpTimerGo(g); }
  else if(cmd==='end'){ mpEnd(g,false); }
  else if(cmd==='look'){ st.screen='show'; mpRender(g); }
  else if(cmd==='fromshow'){
    st.endInfo=st.endInfo||{found:st.found,total:st.cards.length/2,ok:false,
                           ran:st.timer.ran,sec:st.timer.sec};
    st.screen='end'; mpRender(g);
  }
  else if(cmd==='again'){
    if(st.src&&st.src.pairs) mpPlay(g,st.src.pairs,st.src.title,st.src.kind);
  }
  else if(cmd==='help'){ st.help=true; mpRender(g); }
  else if(cmd==='closehelp'){ st.help=false; mpRender(g); }
}
function mpInit(g){
  const d=mpD(g), st=d.st, win=g.querySelector('.mp-win');
  if(!win) return;
  win.addEventListener('click',ev=>{
    const t=ev.target;
    if(!t||!t.closest) return;
    const card=t.closest('[data-mp-card]');
    if(card){ ev.stopPropagation(); mpFlip(g,+card.dataset.mpCard); return; }
    const tile=t.closest('[data-mp-tile]');
    if(tile){
      ev.stopPropagation();
      st.pickSel=+tile.dataset.mpTile;
      mpRender(g);
      return;
    }
    const dot=t.closest('[data-mp-dot]');
    if(dot){ ev.stopPropagation(); st.edit.page=+dot.dataset.mpDot; mpRender(g); return; }
    const pairCard=t.closest('.mp-epair');
    if(pairCard && t.tagName!=='INPUT'){
      const inp=pairCard.querySelector('input');
      if(inp) inp.focus();
      return;
    }
    const b=t.closest('[data-mp-cmd]');
    if(b){ ev.stopPropagation(); mpCmd(g,b.dataset.mpCmd); }
  });
  win.addEventListener('input',ev=>{
    const t=ev.target;
    if(!t||!t.dataset) return;
    if(t.hasAttribute('data-mp-etitle')){
      st.ownTitle=t.value; return;
    }
    if(t.dataset.mpIn!==undefined){
      const p=t.dataset.mpIn.split(':'), i=+p[0], k=+p[1];
      mpSlots(d)[i][k]=t.value;
    }
  });
  win.addEventListener('pointerdown',ev=>{
    if(ev.target&&ev.target.closest&&ev.target.closest('.mp-help')) ev.stopPropagation();
  });
  if(d.start==='game'){
    if(d.type==='readymade'&&d.game&&d.game.length) mpPlay(g,d.game,d.title,'ready');
    else if(d.pairs&&d.pairs.length) mpPlay(g,d.pairs,d.own||'','custom');
    else { st.screen='start'; mpRender(g); }
  } else {
    mpRender(g);
  }
}
document.querySelectorAll('g[data-mp]').forEach(g=>mpInit(g));

/* ---------- Chart maker (chart) ------------------------------------- */
// Labels de/en/es verbatim from the locale SWFs; the French strings there are
// mistranslated ("Marqueur de tableau" for "Chart maker", "Histogramme" for
// "Line graph") and are given correctly here.
const CH_I18N={
 de:{ch_app:'Diagramm Assistent',ch_bar:'Balkendiagramm',ch_line:'Liniendiagramm',
     ch_pie:'Tortendiagramm',ch_table:'Tabelle anzeigen',
     ch_label:'Bezeichnung',ch_value:'Wert',ch_title:'Diagramm-Überschrift'},
 en:{ch_app:'Chart maker',ch_bar:'Bar chart',ch_line:'Line graph',ch_pie:'Pie chart',
     ch_table:'Show table',ch_label:'Label',ch_value:'Value',ch_title:'Chart title'},
 fr:{ch_app:'Assistant graphique',ch_bar:'Diagramme à barres',
     ch_line:'Graphique linéaire',ch_pie:'Diagramme circulaire',
     ch_table:'Afficher le tableau',ch_label:'Étiquette',ch_value:'Valeur',
     ch_title:'Titre du graphique'},
 es:{ch_app:'Generador de gráficos',ch_bar:'Gráfico de barras',
     ch_line:'Gráfico de líneas',ch_pie:'Gráfico circular',
     ch_table:'Mostrar tabla',ch_label:'Etiqueta',ch_value:'Valor',
     ch_title:'Título del gráfico'}
};
Object.keys(CH_I18N).forEach(k=>{ if(I18N[k]) Object.assign(I18N[k],CH_I18N[k]); });
function chW(k){ const t=I18N[uiSprache]||I18N.en; return (t&&t[k])||k; }
function chEsc(s){ return String(s===undefined||s===null?'':s)
  .replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;')
  .replace(/"/g,'&quot;'); }
function chR2(x){ return Math.round(x*100)/100; }
const CH_COLOR=['#4DAAA7','#A6F26A','#EC612A','#F7CD55'];
const CH_H=398, CH_W=584;                   // design size of the sample widget
function chData(g){
  if(g._ch) return g._ch;
  let d={};
  try{ d=JSON.parse(g.dataset.chData||'{}'); }catch(e){ d={}; }
  d.type=(d.type==='line'||d.type==='pie')?d.type:'bar';
  d.table=d.table!==false;
  const rows=[];
  (d.rows||[]).forEach(r=>rows.push([String((r&&r[0])||''),String((r&&r[1])||'')]));
  while(rows.length<12) rows.push(['','']);
  d.rows=rows.slice(0,12);
  // value cells in the notation of the UI language ("80.5" from a file -> "80,5")
  d.rows.forEach(r=>{ r[1]=chNumInput(r[1]); });
  g._ch=d; return d;
}
function chNum(s){
  s=String(s===undefined||s===null?'':s).replace(',','.').trim();
  if(s===''||!/^[-+]?([0-9]+[.]?[0-9]*|[.][0-9]+)$/.test(s)) return null;
  const v=parseFloat(s);
  return isFinite(v)?v:null;
}
// decimal separator of the UI language (de/fr/es comma, en dot)
function chDec(){ return (uiSprache==='en')?'.':','; }
// Value cell filter: digits, sign and separators only, letters are dropped.
// The separator is mapped to the UI notation unless it is a thousands block
// (exactly three digits behind it: "1.234" in German is 1234).
function chNumInput(s){
  s=String(s===undefined||s===null?'':s).trim();
  const dec=chDec(), grp=(dec==='.')?',':'.';
  let sign='';
  if(s[0]==='-'||s[0]==='+'){ sign=s[0]; s=s.slice(1); }
  let raw='';
  for(let i=0;i<s.length;i++){
    const c=s[i];
    if((c>='0'&&c<='9')||c===dec||c===grp) raw+=c;
  }
  const iDec=raw.lastIndexOf(dec), iGrp=raw.lastIndexOf(grp);
  let pos=-1;
  if(iDec>=0) pos=iDec;
  else if(iGrp>=0 && (raw.length-iGrp-1)!==3) pos=iGrp;
  let whole=raw, frac='';
  if(pos>=0){ whole=raw.slice(0,pos); frac=raw.slice(pos+1); }
  const dig=x=>x.replace(/[^0-9]/g,'');
  whole=dig(whole); frac=dig(frac);
  if(whole===''&&frac==='') return sign;
  return sign+whole+(pos>=0?(dec+frac):'');
}
// a data point is a row with label AND number
function chPoints(d){
  const out=[];
  d.rows.forEach(r=>{
    const l=String(r[0]||'').trim(), v=chNum(r[1]);
    if(l!==''&&v!==null) out.push({l:l,v:v});
  });
  return out;
}
// smallest round step (1,2,5 x 10^k) giving at most 5 intervals: 40 -> 10,
// empty state 100 -> 20
function chScale(maxv){
  if(!(maxv>0)) return {top:100,step:20};
  for(let k=0;k<8;k++){
    for(let j=0;j<3;j++){
      const st=[1,2,5][j]*Math.pow(10,k);
      if(Math.ceil(maxv/st)<=5) return {top:Math.ceil(maxv/st)*st,step:st};
    }
  }
  return {top:100000,step:100000};
}
function chNumText(v){
  const r=Math.round(v*100)/100;
  return (Math.abs(r-Math.round(r))<1e-9)?String(Math.round(r))
    :String(r).replace('.',chDec());
}
function chTitle(d){ return String(d.title||'').trim()||chW('ch_title'); }
// Catmull-Rom, control points clamped to the y range of both end points --
// otherwise the curve overshoots a plateau (10/40/40/10 ran over the title).
function chSmooth(pts){
  if(!pts.length) return '';
  if(pts.length===1) return 'M'+pts[0][0]+','+pts[0][1];
  const clamp=(v,a,b)=>Math.min(Math.max(v,Math.min(a,b)),Math.max(a,b));
  let d='M'+pts[0][0]+','+pts[0][1];
  for(let i=0;i<pts.length-1;i++){
    const p0=pts[i-1]||pts[i], p1=pts[i], p2=pts[i+1], p3=pts[i+2]||pts[i+1];
    const c1x=p1[0]+(p2[0]-p0[0])/6, c1y=clamp(p1[1]+(p2[1]-p0[1])/6,p1[1],p2[1]);
    const c2x=p2[0]-(p3[0]-p1[0])/6, c2y=clamp(p2[1]-(p3[1]-p1[1])/6,p1[1],p2[1]);
    d+='C'+chR2(c1x)+','+chR2(c1y)+' '+chR2(c2x)+','+chR2(c2y)
      +' '+chR2(p2[0])+','+chR2(p2[1]);
  }
  return d;
}
function chSlice(cx,cy,r,a,b,fill){
  const x1=cx+Math.cos(a)*r, y1=cy+Math.sin(a)*r;
  const x2=cx+Math.cos(b)*r, y2=cy+Math.sin(b)*r;
  const big=(b-a)>Math.PI?1:0;
  if(b-a>=2*Math.PI-1e-6)
    return '<circle cx="'+chR2(cx)+'" cy="'+chR2(cy)+'" r="'+chR2(r)+'" fill="'+fill+'"/>';
  return '<path d="M'+chR2(cx)+','+chR2(cy)+' L'+chR2(x1)+','+chR2(y1)
    +' A'+chR2(r)+','+chR2(r)+' 0 '+big+' 1 '+chR2(x2)+','+chR2(y2)
    +' Z" fill="'+fill+'"/>';
}
function chAxes(W,H,d,kind,pts){
  const font='Arial,Helvetica,sans-serif';
  const col1=String(d.col1||'').trim()||chW('ch_label');
  const col2=String(d.col2||'').trim()||chW('ch_value');
  let maxv=0;
  pts.forEach(p=>{ maxv=Math.max(maxv,Math.abs(p.v)); });
  const S=chScale(maxv), top=S.top, step=S.step;
  const L=42, R=W-10, O=34, U=Math.max(O+40,H-56);
  const y=v=>U-(U-O)*(v/top);
  const n=Math.max(1,pts.length), slot=(R-L)/n;
  const cx=i=>L+slot*(i+0.5);
  let s='';
  s+='<text x="'+chR2(W/2)+'" y="17" text-anchor="middle" font-family="'+font
    +'" font-size="13.5" font-weight="700" fill="#111">'+chEsc(chTitle(d))+'</text>';
  s+='<text x="'+chR2(L-32)+'" y="17" font-family="'+font
    +'" font-size="12.5" font-weight="700" fill="#111">'+chEsc(col2)+'</text>';
  for(let v=0;v<=top+1e-9;v+=step){
    const yy=chR2(y(v));
    s+='<line x1="'+L+'" y1="'+yy+'" x2="'+R+'" y2="'+yy
      +'" stroke="#dcdcdc" stroke-width="1"/>';
    s+='<text x="'+(L-10)+'" y="'+chR2(yy+4)+'" text-anchor="end" font-family="'+font
      +'" font-size="11.5" font-weight="700" fill="#2e2e33">'
      +chNumText(v)+'</text>';
  }
  s+='<line x1="'+L+'" y1="'+(O-6)+'" x2="'+L+'" y2="'+U
    +'" stroke="#79AD4A" stroke-width="4"/>';
  s+='<line x1="'+L+'" y1="'+U+'" x2="'+R+'" y2="'+U
    +'" stroke="#79AD4A" stroke-width="4"/>';
  for(let v=0;v<=top+1e-9;v+=step)
    s+='<line x1="'+(L-9)+'" y1="'+chR2(y(v))+'" x2="'+(L+2)+'" y2="'+chR2(y(v))
      +'" stroke="#79AD4A" stroke-width="4"/>';
  for(let v=step/2;v<top-1e-9;v+=step)
    s+='<line x1="'+(L-5)+'" y1="'+chR2(y(v))+'" x2="'+(L+1)+'" y2="'+chR2(y(v))
      +'" stroke="#79AD4A" stroke-width="3"/>';
  if(kind==='bar'){
    const bw=Math.max(4,slot*0.56);
    pts.forEach((p,i)=>{
      const x=chR2(cx(i)-bw/2), yy=chR2(y(p.v));
      s+='<rect x="'+x+'" y="'+yy+'" width="'+chR2(bw)+'" height="'+chR2(Math.max(0,U-yy))
        +'" fill="'+CH_COLOR[i%CH_COLOR.length]+'"/>';
    });
  } else if(pts.length){
    const path=chSmooth(pts.map((p,i)=>[chR2(cx(i)),chR2(y(p.v))]));
    s+='<path d="'+path+'" fill="none" stroke="#000" stroke-opacity="0.4"'
      +' stroke-width="5" transform="translate(2.5,3)"/>';
    s+='<path d="'+path+'" fill="none" stroke="#E7522A" stroke-width="4.5"/>';
  }
  pts.forEach((p,i)=>{
    s+='<text x="'+chR2(cx(i))+'" y="'+chR2(U+17)+'" text-anchor="middle" font-family="'
      +font+'" font-size="12" font-weight="700" fill="'+CH_COLOR[i%CH_COLOR.length]+'">'
      +chEsc(p.l)+'</text>';
  });
  s+='<text x="'+chR2((L+R)/2)+'" y="'+chR2(U+34)+'" text-anchor="middle" font-family="'
    +font+'" font-size="12.5" font-weight="700" fill="#111">'+chEsc(col1)+'</text>';
  return s;
}
function chPie(W,H,d,pts){
  const font='Arial,Helvetica,sans-serif';
  let s='<text x="'+chR2(W/2)+'" y="17" text-anchor="middle" font-family="'+font
    +'" font-size="13.5" font-weight="700" fill="#111">'+chEsc(chTitle(d))+'</text>';
  let sum=0;
  pts.forEach(p=>{ if(p.v>0) sum+=p.v; });
  if(sum<=0) return s;
  const cx=W/2, cy=H/2+10;
  const R=Math.max(24,Math.min(W*0.38,H*0.30));
  let a=-Math.PI/2, slices='';
  pts.forEach((p,i)=>{
    if(p.v<=0) return;
    const b=a+2*Math.PI*p.v/sum;
    slices+=chSlice(cx,cy,R,a,b,CH_COLOR[i%CH_COLOR.length]);
    a=b;
  });
  s+='<g style="filter:drop-shadow(2px 3px 4px rgba(0,0,0,.45))">'+slices+'</g>';
  a=-Math.PI/2;
  pts.forEach((p,i)=>{
    if(p.v<=0) return;
    const w=2*Math.PI*p.v/sum, mid=a+w/2;
    a+=w;
    const dx=Math.cos(mid), dy=Math.sin(mid);
    const p0=[cx+dx*R*0.97, cy+dy*R*0.97];
    const p1=[cx+dx*R*1.14, cy+dy*R*1.14];
    const right=dx>=0;
    const tx=right?Math.min(W-4,cx+R*1.22):Math.max(4,cx-R*1.22);
    s+='<polyline points="'+chR2(p0[0])+','+chR2(p0[1])+' '+chR2(p1[0])+','+chR2(p1[1])
      +' '+chR2(tx)+','+chR2(p1[1])+'" fill="none" stroke="#333" stroke-width="1.2"/>';
    const anchor=right?'start':'end';
    const pct=Math.round(100*p.v/sum);
    s+='<text x="'+chR2(tx)+'" y="'+chR2(p1[1]-3)+'" text-anchor="'+anchor
      +'" font-family="'+font+'" font-size="12" font-weight="700" fill="#111">'
      +chEsc(p.l)+':</text>';
    s+='<text x="'+chR2(tx)+'" y="'+chR2(p1[1]+13)+'" text-anchor="'+anchor
      +'" font-family="'+font+'" font-size="12" font-weight="700" fill="#111">'
      +chEsc(chNumText(p.v))+' ('+pct+'%)</text>';
  });
  return s;
}
// chart field size from the widget box, not measured: later pages are still
// display:none at load and clientWidth would be 0.
function chBox(g){
  const d=chData(g);
  const w=parseFloat(g.dataset.chW||'')||CH_W;
  const h=parseFloat(g.dataset.chH||'')||CH_H;
  const sc=Math.max(0.05,h/CH_H);
  const width=chR2(w/sc);
  return {sc:sc, width:width,
          W:Math.round(Math.max(120,width-14-(d.table?204:0))),
          H:CH_H-38-37};
}
function chDraw(g){
  const d=chData(g), box=g.querySelector('[data-ch-chart]');
  if(!box) return;
  const M=chBox(g), W=M.W, H=M.H;
  const pts=chPoints(d);
  const body=(d.type==='pie')?chPie(W,H,d,pts):chAxes(W,H,d,d.type,pts);
  box.innerHTML='<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 '+W+' '+H
    +'" width="'+W+'" height="'+H+'">'+body+'</svg>';
}
function chBuild(g){
  const d=chData(g), win=g.querySelector('.ch-win');
  if(!win) return;
  const M=chBox(g), width=M.width, sc=M.sc;
  const t1=String(d.col1||'').trim()||chW('ch_label');
  const t2=String(d.col2||'').trim()||chW('ch_value');
  const uid=(g.dataset.chUid||'ch');
  let rowsHtml='';
  for(let i=0;i<d.rows.length;i++){
    rowsHtml+='<div class="ch-tr"><input class="ch-in" data-ch-cell="'+i+':0" value="'
      +chEsc(d.rows[i][0])+'"><input class="ch-in" data-ch-cell="'+i+':1" value="'
      +chEsc(d.rows[i][1])+'"></div>';
  }
  const radio=(v,k)=>'<label class="ch-rb"><input type="radio" name="ch-art-'+uid+'" '
    +'data-ch-art="'+v+'"'+(d.type===v?' checked':'')+'> '+chEsc(chW(k))+'</label>';
  win.innerHTML='<div class="ch-panel" style="width:'+width
    +'px;transform:scale('+sc+')">'
    +'<div class="ch-head">'+chEsc(chW('ch_app'))+'</div>'
    +'<div class="ch-body">'
      +'<div class="ch-table" data-ch-table'+(d.table?'':' hidden')+'>'
        +'<div class="ch-thead"><span>'+chEsc(t1)+'</span><span>'+chEsc(t2)+'</span></div>'
        +rowsHtml+'</div>'
      +'<div class="ch-chart" data-ch-chart></div>'
    +'</div>'
    +'<div class="ch-foot">'
      +'<label class="ch-cb"><input type="checkbox" data-ch-tab'
      +(d.table?' checked':'')+'> '+chEsc(chW('ch_table'))+'</label>'
      +radio('bar','ch_bar')+radio('line','ch_line')+radio('pie','ch_pie')
    +'</div>'
  +'</div>';
  chDraw(g);
}
function chInit(g){
  chBuild(g);
  const win=g.querySelector('.ch-win');
  if(!win||win._chInit) return;
  win._chInit=1;
  win.addEventListener('click',ev=>{
    const t=ev.target;
    if(!t||!t.closest) return;
    const kind=t.closest('[data-ch-art]');
    if(kind){
      chData(g).type=kind.dataset.chArt;
      chDraw(g);
      ev.stopPropagation();
      return;
    }
    if(t.closest('[data-ch-tab]')){
      const d=chData(g);
      d.table=!!t.closest('[data-ch-tab]').checked;
      const tb=win.querySelector('[data-ch-table]');
      if(tb) tb.hidden=!d.table;
      chDraw(g);
      ev.stopPropagation();
      return;
    }
    // click in a table row but beside the input: focus the field at the pointer
    const tr=t.closest('.ch-tr');
    if(tr&&t.tagName!=='INPUT'){
      const fields=[...tr.querySelectorAll('input')];
      let best=fields[0], dist=1e9;
      fields.forEach(inp=>{
        const b=inp.getBoundingClientRect();
        const dx=(ev.clientX<b.left)?(b.left-ev.clientX)
                :((ev.clientX>b.right)?(ev.clientX-b.right):0);
        if(dx<dist){ dist=dx; best=inp; }
      });
      if(best) best.focus();
      ev.stopPropagation();
    }
  });
  win.addEventListener('input',ev=>{
    const t=ev.target;
    if(!t||!t.dataset||t.dataset.chCell===undefined) return;
    const d=chData(g), p=t.dataset.chCell.split(':'), i=+p[0], k=+p[1];
    if(k===1){
      const clean=chNumInput(t.value);
      if(clean!==t.value) t.value=clean;
      if(d.rows[i]) d.rows[i][k]=clean;
    } else if(d.rows[i]){
      d.rows[i][k]=t.value;
    }
    chDraw(g);
  });
}
document.querySelectorAll('g[data-ch]').forEach(g=>chInit(g));

/* ---------- Calculator (Calculator.swf) ------------------------------ */
// Keypad and function set from the reference file; the arithmetic is a school
// calculator: × and ÷ before + and −, brackets. Function keys stand in front
// of their argument (sin 30 = 0.5), x², 1/x and n! work on the value shown.
const KA_I18N={
 de:{ka_bs:'Rücktaste',ka_err:'Fehler'},
 en:{ka_bs:'Backspace',ka_err:'Error'},
 fr:{ka_bs:'Retour arrière',ka_err:'Erreur'},
 es:{ka_bs:'Retroceso',ka_err:'Error'}
};
Object.keys(KA_I18N).forEach(k=>{ if(I18N[k]) Object.assign(I18N[k],KA_I18N[k]); });
function kaW(k){ const t=I18N[uiSprache]||I18N.en; return (t&&t[k])||k; }
function kaEsc(s){ return String(s===undefined||s===null?'':s)
  .replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;')
  .replace(/"/g,'&quot;'); }
// decimal separator of the UI language (de/fr/es comma, en dot)
function kaDec(){ return (uiSprache==='en')?'.':','; }
// design size of each keypad = the widget box in the reference file
const KA_SIZE={simple:[237,352],scientific:[449,316]};
const KA_W=237, KA_H=352;
// rows of keys: [key, columns, style]; style g=grey l=purple k=dark w=white
// b=blue. The scientific keypad has eight columns.
const KA_LAYOUT={
 simple:[
  [['bs',2,'g'],['ce',1,'g'],['c',1,'g']],
  [['mc',1,'l'],['m+',1,'l'],['m-',1,'l'],['mr',1,'l']],
  [['inv',1,'k'],['neg',1,'k'],['pct',1,'k'],['sqrt',1,'k']],
  [['7',1,'w'],['8',1,'w'],['9',1,'w'],['mul',1,'k']],
  [['4',1,'w'],['5',1,'w'],['6',1,'w'],['div',1,'k']],
  [['1',1,'w'],['2',1,'w'],['3',1,'w'],['add',1,'k']],
  [['0',1,'w'],['dot',1,'w'],['eq',1,'b'],['sub',1,'k']]
 ],
 scientific:[
  [['pi',1,'l'],['int',1,'l'],['lparen',1,'l'],['rparen',1,'l'],
   ['bs',2,'g'],['ce',1,'g'],['c',1,'g']],
  [['ln',1,'l'],['fact',1,'l'],['exp',1,'l'],['mc',1,'l'],
   ['drg',1,'k'],['neg',1,'k'],['pct',1,'k'],['div',1,'k']],
  [['log',1,'l'],['inv',1,'l'],['root',1,'l'],['mr',1,'l'],
   ['7',1,'w'],['8',1,'w'],['9',1,'w'],['mul',1,'k']],
  [['sinh',1,'l'],['sin',1,'l'],['pow',1,'l'],['ms',1,'l'],
   ['4',1,'w'],['5',1,'w'],['6',1,'w'],['sub',1,'k']],
  [['cosh',1,'l'],['cos',1,'l'],['sqrt',1,'l'],['m+',1,'l'],
   ['1',1,'w'],['2',1,'w'],['3',1,'w'],['add',1,'k']],
  [['tanh',1,'l'],['tan',1,'l'],['sq',1,'l'],['m-',1,'l'],
   ['0',2,'w'],['dot',1,'w'],['eq',1,'b']]
 ]
};
const KA_LABEL={ce:'CE',c:'C',mc:'mc','m+':'m+','m-':'m\u2212',mr:'mr',ms:'ms',
  inv:'1/x',neg:'+/\u2212',pct:'%',sqrt:'\u221a',mul:'\u00d7',div:'\u00f7',add:'+',
  sub:'\u2212',eq:'=',dot:'.',pi:'\u03c0',int:'int',lparen:'(',rparen:')',
  ln:'ln',log:'log',fact:'n!',exp:'exp',drg:'drg',root:'\u02e3\u221ay',
  pow:'y\u02e3',sq:'x\u00b2',sin:'sin',cos:'cos',tan:'tan',sinh:'sinh',
  cosh:'cosh',tanh:'tanh',shift:'SHIFT',e:'e',ex:'e\u02e3',tenx:'10\u02e3',
  asin:'sin\u207b\u00b9',acos:'cos\u207b\u00b9',atan:'tan\u207b\u00b9',
  asinh:'sinh\u207b\u00b9',acosh:'cosh\u207b\u00b9',atanh:'tanh\u207b\u00b9',
  cbrt:'\u221b',cube:'x\u00b3'};
// SHIFT layer, as on the school calculator: e sits on pi, e^x on ln, 10^x on
// log, the inverse functions on sin/cos/tan and sinh/cosh/tanh, the cube root
// on sqrt and x^3 on x^2.
const KA_SHIFT={pi:'e',ln:'ex',log:'tenx',sin:'asin',cos:'acos',tan:'atan',
  sinh:'asinh',cosh:'acosh',tanh:'atanh',sqrt:'cbrt',sq:'cube'};
function kaLabel(k){ return (k==='bs')?kaW('ka_bs'):(KA_LABEL[k]!==undefined?KA_LABEL[k]:k); }
function kaFmt(x){
  if(!isFinite(x)) return kaW('ka_err');
  if(x===0) return '0';
  const a=Math.abs(x);
  let s;
  if(a>=1e12||a<1e-9){
    s=x.toExponential(11).replace(/(\\.\\d*[1-9])0+e/,'$1e').replace(/\\.0+e/,'e');
  } else {
    s=String(Number(x.toPrecision(12)));
  }
  return s.replace('.',kaDec());
}
function kaState(g){
  if(g._ka) return g._ka;
  g._ka={val:0,entry:null,acc:null,op:null,stack:[],fresh:true,arg:false,
         mem:0,err:false,lastOp:null,lastArg:null,ang:'deg',shift:false};
  return g._ka;
}
const KA_PREC={add:1,sub:1,mul:2,div:2,exp:3,pow:3,root:3};
// right associative: y^x, x-root-y
const KA_RIGHT={pow:1,root:1};
// in front of the argument
const KA_PREFIX={sqrt:1,int:1,ln:1,log:1,sin:1,cos:1,tan:1,sinh:1,cosh:1,tanh:1,
  ex:1,tenx:1,asin:1,acos:1,atan:1,asinh:1,acosh:1,atanh:1,cbrt:1};
// on the value shown
const KA_UNARY={inv:1,sq:1,fact:1,cube:1};
function kaVal(st){ return st.entry!==null?Number(st.entry):st.val; }
function kaShow(g,st){
  const d=g.querySelector('[data-ka-disp]');
  if(d){
    if(st.err) d.textContent=kaW('ka_err');
    else d.textContent=(st.entry!==null)?st.entry.replace('.',kaDec()):kaFmt(st.val);
  }
  const ang=g.querySelector('[data-ka-angle]');
  if(ang){
    ang.querySelectorAll('[data-ka-m]').forEach(m=>{
      m.classList.toggle('ka-on',m.dataset.kaM===st.ang);
    });
  }
  const sh=g.querySelector('[data-ka-s]');
  if(sh) sh.classList.toggle('ka-on',!!st.shift);
  const shb=g.querySelector('[data-ka-k="shift"]');
  if(shb) shb.classList.toggle('ka-on',!!st.shift);
}
function kaZero(st){
  st.val=0; st.entry=null; st.fresh=true; st.err=false; st.arg=false;
  st.stack=[]; st.acc=null; st.op=null; st.lastOp=null;
}
// one operation; null = not computable (division by zero, overflow, ...)
function kaApply(a,o,b){
  let r;
  if(o==='add') r=a+b;
  else if(o==='sub') r=a-b;
  else if(o==='mul') r=a*b;
  else if(o==='div'){ if(b===0) return null; r=a/b; }
  else if(o==='exp') r=a*Math.pow(10,b);
  else if(o==='pow'){
    if(a===0&&b===0) return null;            // 0^0: error, as on the school calculator
    if(a<0&&Math.abs(b-Math.round(b))>1e-12) return null;
    r=Math.pow(a,b);
  }
  else if(o==='root'){
    if(b===0) return null;
    if(a<0){
      if(Math.abs(b-Math.round(b))>1e-12||Math.round(b)%2===0) return null;
      r=-(Math.round(b)===3?Math.cbrt(-a):Math.pow(-a,1/b));
    } else r=(Math.round(b)===3)?Math.cbrt(a):Math.pow(a,1/b);
  }
  else return null;
  return isFinite(r)?r:null;
}
function kaFact(n){
  if(n<0||n>170||Math.abs(n-Math.round(n))>1e-12) return null;
  let r=1;
  for(let i=2;i<=Math.round(n);i++) r*=i;
  return r;
}
function kaRad(st,x){
  // full turns are dropped BEFORE the conversion: 1e9 degrees would otherwise
  // lose its last digits in the radian value
  if(st.ang==='deg'){ return (((x%360)+360)%360)*Math.PI/180; }
  if(st.ang==='grad'){ return (((x%400)+400)%400)*Math.PI/200; }
  return x;
}
// the other way round: inverse functions return an angle in the current unit
function kaGrad(st,a){
  if(st.ang==='deg') return a*180/Math.PI;
  if(st.ang==='grad') return a*200/Math.PI;
  return a;
}
// sin/cos/tan of a right angle stay 0/1 instead of 6e-17
function kaSnap(x){ return Math.abs(x)<1e-12?0:x; }
function kaFn(st,key,v){
  switch(key){
    case 'sin': return kaSnap(Math.sin(kaRad(st,v)));
    case 'cos': return kaSnap(Math.cos(kaRad(st,v)));
    case 'tan':
      if(Math.abs(Math.cos(kaRad(st,v)))<1e-12) return null;
      return kaSnap(Math.tan(kaRad(st,v)));
    case 'sinh': return Math.sinh(v);
    case 'cosh': return Math.cosh(v);
    case 'tanh': return Math.tanh(v);
    case 'ln': return v>0?Math.log(v):null;
    case 'log': return v>0?Math.log10(v):null;
    case 'sqrt': return v>=0?Math.sqrt(v):null;
    case 'cbrt': return Math.cbrt(v);
    case 'sq': return v*v;
    case 'cube': return v*v*v;
    case 'inv': return v!==0?1/v:null;
    case 'int': return Math.trunc(v);
    case 'fact': return kaFact(v);
    case 'ex': return Math.exp(v);
    case 'tenx': return Math.pow(10,v);
    case 'asin': return v<-1||v>1?null:kaGrad(st,Math.asin(v));
    case 'acos': return v<-1||v>1?null:kaGrad(st,Math.acos(v));
    case 'atan': return kaGrad(st,Math.atan(v));
    case 'asinh': return Math.asinh(v);
    case 'acosh': return v<1?null:Math.acosh(v);
    case 'atanh': return v<=-1||v>=1?null:Math.atanh(v);
  }
  return null;
}
// Frames on the stack: an operator of higher precedence (`op`), an open
// bracket (`paren`) or a function waiting for its argument (`fn`). Every
// frame keeps the outer acc/op, so the outer state returns when it closes.
// `=` and `M+`/`M−` finish everything that is pending. `=` twice repeats the
// last operation.
function kaFinish(st){
  let r=kaVal(st), lo=null, lr=null;
  if(st.op===null&&!st.stack.length){
    if(st.lastOp!==null) return kaApply(r,st.lastOp,st.lastArg);
    return r;
  }
  if(st.op!==null){
    lo=st.op; lr=r;
    r=kaApply(st.acc,st.op,r);
    if(r===null) return null;
  }
  while(st.stack.length){
    const t=st.stack.pop();
    if(t.t==='fn'){
      r=kaFn(st,t.fn,r);
      if(r===null||!isFinite(r)) return null;
    }
    if(t.op!==null){
      lo=t.op; lr=r;
      r=kaApply(t.acc,t.op,r);
      if(r===null) return null;
    }
  }
  st.lastOp=lo; st.lastArg=lr;
  return r;
}
// Entry is text (decimal separator of the UI, up to 12 digits), results are
// numbers with full precision, rounded only for the display. `%` as on a
// school calculator: a+b% = a + a*b/100, alone b/100. `exp` is ×10^b,
// `pow` y^x, `root` means the y-th root of x. DEG/RAD/GRAD holds 400 gon.
function kaPress(g,key){
  const st=kaState(g), digit=/^[0-9]$/.test(key);
  const sci=(g.dataset.kaKind!=='simple');
  if(st.err){
    if(key==='c'||key==='ce'||key==='mc'){ /* handled below */ }
    else if(digit||key==='dot') kaZero(st);
    else { kaShow(g,st); return; }
  }
  if(digit){
    if(st.err) kaZero(st);
    if(st.fresh){ st.entry=key; st.fresh=false; }
    else {
      let e=(st.entry===null)?'0':st.entry;
      if(e==='0') e=key;
      else if(e.replace(/[-.]/g,'').length<12) e=e+key;
      st.entry=e;
    }
    st.arg=true; kaShow(g,st); return;
  }
  if(key==='dot'){
    if(st.err) kaZero(st);
    if(st.fresh){ st.entry='0.'; st.fresh=false; }
    else {
      let e=(st.entry===null)?'0':st.entry;
      if(e.indexOf('.')<0) e+='.';
      st.entry=e;
    }
    st.arg=true; kaShow(g,st); return;
  }
  if(key==='bs'){
    if(!st.fresh){
      let e=(st.entry===null)?'':st.entry;
      e=e.slice(0,-1);
      st.entry=(e===''||e==='-')?'0':e;
      st.arg=true;
    }
    kaShow(g,st); return;
  }
  if(key==='ce'){
    st.val=0; st.entry=null; st.fresh=true; st.arg=false;
    kaShow(g,st); return;
  }
  if(key==='c'){ kaZero(st); kaShow(g,st); return; }
  if(key==='neg'){
    if(st.entry!==null){
      st.entry=(st.entry.charAt(0)==='-')?st.entry.slice(1):('-'+st.entry);
    } else {
      st.val=-st.val;
    }
    st.arg=true; kaShow(g,st); return;
  }
  if(key==='pi'||key==='e'){
    st.val=(key==='pi')?Math.PI:Math.E;
    st.entry=null; st.fresh=true; st.arg=true;
    kaShow(g,st); return;
  }
  if(key==='drg'){
    st.ang=(st.ang==='deg')?'rad':(st.ang==='rad')?'grad':'deg';
    kaShow(g,st); return;
  }
  if(KA_PREFIX[key]&&(sci||key!=='sqrt')){
    if(st.arg) kaPress(g,'mul');            // 30 sin 30 = 30 x sin(30)
    st.stack.push({t:'fn',acc:st.acc,op:st.op,fn:key});
    st.acc=null; st.op=null; st.val=0; st.entry=null; st.fresh=true; st.arg=false;
    kaShow(g,st); return;
  }
  if(KA_UNARY[key]||(!sci&&key==='sqrt')){
    const v=kaVal(st), r=kaFn(st,key,v);
    if(r===null||!isFinite(r)){ st.err=true; kaShow(g,st); return; }
    st.val=r; st.entry=null; st.fresh=true; st.arg=true; kaShow(g,st); return;
  }
  if(key==='lparen'){
    if(st.arg) kaPress(g,'mul');            // 2(3+4) = 2 x (3+4)
    st.stack.push({t:'paren',acc:st.acc,op:st.op});
    st.acc=null; st.op=null; st.val=0; st.entry=null; st.fresh=true; st.arg=false;
    kaShow(g,st); return;
  }
  if(key==='rparen'){
    let idx=-1;
    for(let i=st.stack.length-1;i>=0;i--){ if(st.stack[i].t==='paren'){ idx=i; break; } }
    if(idx<0){ kaShow(g,st); return; }      // no bracket open
    let r=kaVal(st);
    if(st.op!==null){
      r=kaApply(st.acc,st.op,r);
      if(r===null){ st.err=true; kaShow(g,st); return; }
    }
    while(st.stack.length-1>idx){
      const t=st.stack.pop();
      if(t.t==='fn'){ r=kaFn(st,t.fn,r); if(r===null||!isFinite(r)){ st.err=true; kaShow(g,st); return; } }
      if(t.op!==null){ r=kaApply(t.acc,t.op,r); if(r===null){ st.err=true; kaShow(g,st); return; } }
    }
    const t=st.stack.pop();
    st.acc=t.acc; st.op=t.op;
    while(st.stack.length&&st.stack[st.stack.length-1].t==='fn'){
      const f=st.stack.pop();                // sin(30): the bracket was its argument
      r=kaFn(st,f.fn,r);
      if(r===null||!isFinite(r)){ st.err=true; kaShow(g,st); return; }
      st.acc=f.acc; st.op=f.op;
    }
    st.val=r; st.entry=null; st.fresh=true; st.arg=true;
    kaShow(g,st); return;
  }
  if(key==='pct'){
    let p=kaVal(st)/100;
    if((st.op==='add'||st.op==='sub')&&st.acc!==null) p=st.acc*p;
    st.val=p; st.entry=null; st.fresh=true; st.arg=true; kaShow(g,st); return;
  }
  if(key==='mc'){ st.mem=0; kaShow(g,st); return; }
  if(key==='ms'){
    st.mem=kaVal(st); kaShow(g,st); return;
  }
  if(key==='m+'||key==='m-'){
    const v=kaFinish(st);
    if(v===null){ st.err=true; kaShow(g,st); return; }
    st.mem+=(key==='m+')?v:-v;
    st.val=v; st.entry=null; st.op=null; st.acc=v; st.fresh=true; st.arg=true;
    kaShow(g,st); return;
  }
  if(key==='mr'){
    st.val=st.mem; st.entry=null; st.fresh=true; st.arg=true;
    kaShow(g,st); return;
  }
  if(KA_PREC[key]!==undefined){
    let v=kaVal(st);
    // a function in front of this value ends here: sin 30 + 1
    if(st.stack.length&&st.stack[st.stack.length-1].t==='fn'){
      while(st.stack.length&&st.stack[st.stack.length-1].t==='fn'){
        const f=st.stack.pop();
        v=kaFn(st,f.fn,v);
        if(v===null||!isFinite(v)){ st.err=true; kaShow(g,st); return; }
        st.acc=f.acc; st.op=f.op;
      }
      st.val=v; st.entry=null; st.fresh=true; st.arg=true;
    }
    if(st.op!==null&&!st.arg){
      st.op=key;                       // operator changed before the next number
    } else if(st.op===null){
      st.acc=v; st.op=key;
    } else if(KA_PREC[key]>KA_PREC[st.op]
              ||(KA_PREC[key]===KA_PREC[st.op]&&KA_RIGHT[key])){
      st.stack.push({t:'op',acc:st.acc,op:st.op});
      st.acc=v; st.op=key;
    } else {
      let r=kaApply(st.acc,st.op,v);
      while(r!==null&&st.stack.length&&st.stack[st.stack.length-1].t==='op'){
        const t=st.stack[st.stack.length-1];
        if(KA_PREC[t.op]<KA_PREC[key]
           ||(KA_RIGHT[key]&&KA_PREC[t.op]===KA_PREC[key])) break;
        st.stack.pop();
        r=kaApply(t.acc,t.op,r);
      }
      if(r===null){ st.err=true; kaShow(g,st); return; }
      st.acc=r; st.op=key;
    }
    st.val=v; st.entry=null; st.fresh=true; st.arg=false; st.lastOp=null;
    kaShow(g,st); return;
  }
  if(key==='eq'){
    const r=kaFinish(st);
    if(r===null){ st.err=true; kaShow(g,st); return; }
    st.val=r; st.entry=null; st.acc=r; st.op=null; st.fresh=true; st.arg=true;
    kaShow(g,st); return;
  }
}
// button labels follow the layer the SHIFT key switches on
function kaSetLabels(g,on){
  g.querySelectorAll('[data-ka-k]').forEach(b=>{
    const k=b.dataset.kaK;
    if(k==='shift') return;
    const kk=(on&&KA_SHIFT[k])?KA_SHIFT[k]:k;
    const t=kaLabel(kk);
    b.textContent=t;
    b.classList.toggle('ka-sm',kk!==k&&t.length>4);
  });
}
function kaBuild(g){
  const win=g.querySelector('.ka-win');
  if(!win) return;
  const kind=g.dataset.kaKind||'simple';
  const rows=KA_LAYOUT[kind];
  if(!rows) return;
  const size=KA_SIZE[kind]||KA_SIZE.simple, sci=(kind!=='simple');
  const disp=sci
    ?('<div class="ka-top">'
      +'<button class="ka-k ka-shift" data-ka-k="shift">'+kaEsc(kaLabel('shift'))+'</button>'
      +'<div class="ka-disp"><span class="ka-angle" data-ka-angle>'
      +'<span class="ka-s" data-ka-s>S</span>'
      +'<span data-ka-m="deg">DEG</span><span data-ka-m="rad">RAD</span>'
      +'<span data-ka-m="grad">GRAD</span></span>'
      +'<span class="ka-num" data-ka-disp>0</span></div></div>')
    :('<div class="ka-disp"><span class="ka-num" data-ka-disp>0</span></div>');
  let html='<div class="ka-panel'+(sci?' ka-sci':'')+'" style="width:'+size[0]
    +'px;height:'+size[1]+'px">'+disp
    +'<div class="ka-pad'+(sci?' ka-pad-8':'')+'">';
  rows.forEach(r=>r.forEach(k=>{
    html+='<button class="ka-k ka-k-'+k[2]+(k[1]>1?' ka-span':'')+'" data-ka-k="'
      +k[0]+'">'+kaEsc(kaLabel(k[0]))+'</button>';
  }));
  html+='</div></div>';
  win.innerHTML=html;
  kaSetLabels(g,false);
  // scale to the widget box, centred (KeepAspectRatio)
  const w=parseFloat(g.dataset.kaW||'')||size[0];
  const h=parseFloat(g.dataset.kaH||'')||size[1];
  const sc=Math.min(w/size[0],h/size[1]);
  const panel=win.querySelector('.ka-panel');
  if(panel) panel.style.transform='scale('+sc+')';
  kaShow(g,kaState(g));
}
function kaInit(g){
  kaBuild(g);
  const win=g.querySelector('.ka-win');
  if(!win||win._kaInit) return;
  win._kaInit=1;
  win.addEventListener('click',ev=>{
    const t=ev.target;
    if(!t||!t.closest) return;
    const b=t.closest('[data-ka-k]');
    if(!b) return;
    let key=b.dataset.kaK;
    const st=kaState(g);
    if(key==='shift'){
      st.shift=!st.shift;
      kaSetLabels(g,st.shift);
      kaShow(g,st);
      ev.stopPropagation();
      return;
    }
    if(st.shift){
      key=KA_SHIFT[key]||key;
      st.shift=false;
      kaSetLabels(g,false);
    }
    kaPress(g,key);
    ev.stopPropagation();
  });
}
document.querySelectorAll('g[data-ka]').forEach(g=>kaInit(g));
</script></body></html>"""


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('input', help='the .etng/.etnt file to convert')
    ap.add_argument('-o', '--out', default='out',
                    help='output directory (index.html is written there)')
    ap.add_argument('--external', action='store_true', help='images as separate files instead of inline')
    ap.add_argument('--profile', help='JSON with per-object adjustments (colour changes)')
    ap.add_argument('--notes', action='store_true',
                    help="also emit the teacher's page notes (default: off)")
    ap.add_argument('--eraser', choices=('auto', 'always', 'never'), default='auto',
                    help='eraser for handwriting: auto = only if the file allows '
                         'handwriting (default), always = always, never = never '
                         '(e.g. for embedding in other board software)')
    ap.add_argument('--transformation', action='store_true',
                    help='objects that are not locked (LockStateValue None) may be '
                         'rotated and scaled (handles). Default: off -- Easiteach '
                         'allows both for "None", we offer it only on request.')
    ap.add_argument('--lang', metavar='CODE', choices=UI_LANGUAGES,
                    help='Pin the interface language of the built file: de, en, '
                         'fr or es. Default: the browser language of the PC '
                         'that opens the file (same idea as the Easiteach '
                         'program setting). Pinning also switches the lesson '
                         'content of the random generators, e.g. an English '
                         'worksheet built on a German PC: --lang en.')
    ap.add_argument('--tts-lang', metavar='CODE',
                    help='preset for speech output (TextToSpeechMode), e.g. de, '
                         'de-de, fr -- start value like the Easiteach program '
                         'setting. In the page the voice is chosen (all voices '
                         'of the PC); the choice is remembered. Without an entry: '
                         'browser default.')
    ap.add_argument('--audio-link', action='store_true',
                    help='original Easiteach behaviour for <PlayAudio>: only LINK '
                         'the external audio files instead of embedding them. '
                         'Default: embed if the file is reachable (everything '
                         'in one file).')
    ap.add_argument('--widget-bar', action='store_true',
                    help='also draw the control bar of the PictureReveal puzzle at the '
                         'bottom. Default: without the bar -- then the puzzle area '
                         'gets smaller (the pieces do not grow into the strip).')
    a = ap.parse_args()
    profile = {}
    if a.profile:
        with open(a.profile, encoding='utf-8') as f:
            profile = json.load(f)
    rep = convert(a.input, a.out, inline=not a.external, profile=profile,
                  notes=a.notes, eraser=a.eraser,
                  transformation=a.transformation,
                  tts_lang=a.tts_lang, widget_bar=a.widget_bar,
                  audio_link=a.audio_link, lang=a.lang)

    print(f'File: {os.path.basename(a.input)}  (format version {rep["version"]})')
    print('Pages:', rep['pages'])
    print('Objects:', dict(sorted(rep['counts'].items(), key=lambda kv: -kv[1])))
    print('Not supported:', sorted(rep['unsupported']) or '—')
    print('Missing images:', rep['missing_images'] or '—')
    if rep.get('image_refs') or rep.get('symbol_counts'):
        # Images used several times are embedded ONCE per page and drawn via
        # <use> -- that decides the file size.
        print(f'Images: {rep.get("image_refs", 0)} reference(s) to '
              f'{rep.get("symbol_counts", 0)} embedded image file(s)')
    print('Effects:', rep['effects'] or '—')
    if rep.get('charts'):
        print(f'Charts (Chart maker): {rep["charts"]} widget(s)')
    if rep.get('calculator'):
        print(f'Calculators: {rep["calculator"]} widget(s)')
    if rep.get('audio') or rep.get('missing_audio'):
        print(f'Audio: {rep.get("audio", 0)} widget(s) embedded, '
              f'{len(rep.get("_audio_data", {}))} file(s) inline, '
              f'{rep.get("audio_auto", 0)} with AutoPlay'
              + (f', {rep["missing_audio"]} without source' if rep.get('missing_audio') else ''))
    if rep.get('page_colors'):
        print(f'Page colours (<Page Color>): {rep["page_colors"]}')
    if rep.get('reflection'):
        print(f'Reflection: {rep["reflection"]} object(s)')
    if rep.get('showhide'):
        print(f'ShowHide (click hides/shows): {rep["showhide"]} object(s)')
    if rep.get('text_frame'):
        print(f'Text frame (<Stroke> on text = box outline): '
              f'{rep["text_frame"]} object(s)')
    if rep.get('motion_path'):
        print(f'Motion path (FollowPathAnimation): {rep["motion_path"]} object(s), '
              f'{rep.get("path_points", 0)} points after simplification')
    if rep.get('blur'):
        print(f'Blur (BlurEffect): {rep["blur"]} object(s)')
    if rep.get('nextprevious'):
        print(f'Page flip (NextPrevious): {rep["nextprevious"]} sign(s)')
    if rep.get('distometer'):
        print(f'Distometer (measuring lines): {rep["distometer"]} labelled, '
              'scale per page from ScalingFactor')
    if rep.get('online_video') or rep.get('browser_window'):
        print(f'Internet content: {rep.get("online_video", 0)} video iframe(s) '
              f'(<OnlineVideo>, needs network), {rep.get("browser_window", 0)} '
              f'white box(es) with URL (<Browser>, cannot be embedded)')
    if rep.get('browser_frame'):
        print(f'Note: {rep["browser_frame"]} browser object(s) had in Easiteach '
              'their own frame (address bar) -- not reproduced, the URL is in the box')
    if rep.get('online_without_url'):
        print(f'WARNING: {rep["online_without_url"]} internet object(s) without CurrentUrl')
    if rep.get('document'):
        print(f'Document object (<Document>): {rep["document"]}, '
              f'{len(rep.get("_documents", {}))} file(s) embedded')
    if rep.get('missing_documents'):
        print(f'WARNING: {rep["missing_documents"]} document source(s) missing')
    if rep.get('unknown_target'):
        print(f'Note: {rep["unknown_target"]} click target(s) point at objects '
              'that no longer exist on this page -- not emitted')
    if rep.get('_paudio_embedded'):
        for _q, _f in rep['_paudio_embedded']:
            print(f'PlayAudio: external file embedded -- {_f}')
    # References leading out of the file are not a conversion error: they are
    # taken over ("as if the file were there") and only reported here.
    for _u in rep.get('_paudio', []):
        print(f'WARNING: PlayAudio points outside the file ({_u}) -- '
              'taken over, must be present on the workstation')
    if rep.get('profile'):
        print(f'Profile colour change applied to {rep["profile"]} object(s)')
    print('Interaction per page (LockStateValue):')
    for p, locks in sorted(rep['locks'].items()):
        print(f'  Page {p}: ' + ', '.join(f'{k}={v}' for k, v in sorted(locks.items())))
    print('Output:', os.path.join(a.out, 'index.html'))
    return 0


if __name__ == '__main__':
    sys.exit(main())
