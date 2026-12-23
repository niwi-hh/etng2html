#!/usr/bin/env python3
"""etng2html-web worker -- convert one file, in its own process.

The converter keeps module level caches (random-generator lesson data), so a
conversion is neither reentrant nor thread safe. The server therefore starts
one worker process per job and reads the result from the files this script
leaves behind.

    worker.py --converter PATH --source PATH --outdir DIR --report PATH [options]

Exit codes: 0 ok, 2 bad arguments, 3 conversion failed.
"""
import argparse
import importlib.util
import json
import os
import sys
import time
import traceback


def load_converter(path):
    """Import the converter module from an arbitrary location."""
    spec = importlib.util.spec_from_file_location('etng2html_converter', path)
    module = importlib.util.module_from_spec(spec)
    sys.modules['etng2html_converter'] = module
    spec.loader.exec_module(module)
    return module


def jsonable(value):
    """Report values are plain data except for the 'unsupported' set."""
    if isinstance(value, set):
        return sorted(value)
    if isinstance(value, dict):
        return {k: jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [jsonable(v) for v in value]
    return value


def public_report(report):
    """Drop internal bookkeeping keys (geometry caches, path bases).

    They are named with a leading underscore by the converter and are of no
    use to the web front end; keeping them would only bloat report.json.
    """
    return {k: jsonable(v) for k, v in report.items() if not k.startswith('_')}


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--converter', required=True)
    ap.add_argument('--source', required=True)
    ap.add_argument('--outdir', required=True)
    ap.add_argument('--report', required=True)
    # converter options, mirroring its command line
    ap.add_argument('--notes', action='store_true')
    ap.add_argument('--eraser', choices=('auto', 'always', 'never'), default='auto')
    ap.add_argument('--lang', choices=('de', 'en', 'fr', 'es'))
    ap.add_argument('--tts-lang')
    ap.add_argument('--transformation', action='store_true')
    ap.add_argument('--widget-bar', action='store_true')
    a = ap.parse_args()

    if not os.path.isfile(a.converter):
        print(f'converter not found: {a.converter}', file=sys.stderr)
        return 2

    try:
        module = load_converter(a.converter)
    except Exception:
        traceback.print_exc()
        return 2

    options = {
        'inline': True,
        'notes': a.notes,
        'eraser': a.eraser,
        'transformation': a.transformation,
        'widget_bar': a.widget_bar,
        'lang': a.lang,
        'tts_lang': a.tts_lang,
    }
    os.makedirs(a.outdir, exist_ok=True)
    started = time.monotonic()
    try:
        report = module.convert(a.source, a.outdir, **options)
    except Exception as exc:
        traceback.print_exc()
        payload = {'ok': False, 'error': f'{type(exc).__name__}: {exc}',
                   'seconds': round(time.monotonic() - started, 1),
                   'converter_version': getattr(module, 'VERSION', '?')}
        with open(a.report, 'w', encoding='utf-8') as f:
            json.dump(payload, f, ensure_ascii=False, indent=1)
        return 3

    seconds = round(time.monotonic() - started, 1)
    payload = {'ok': True, 'seconds': seconds,
               'converter_version': getattr(module, 'VERSION', '?'),
               'report': public_report(report)}
    with open(a.report, 'w', encoding='utf-8') as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)

    # short summary for the job log
    pages = report.get('pages', 0)
    unsupported = sorted(report.get('unsupported') or [])
    print(f'etng2html {payload["converter_version"]}: {pages} page(s) '
          f'in {seconds} s')
    if unsupported:
        print(f'not supported: {", ".join(unsupported)}')
    missing = report.get('missing_images') or []
    if missing:
        print(f'missing images: {len(missing)}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
