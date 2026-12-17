"""Run once per machine. Compare only fixed synthetic inputs, never user data."""
import argparse
import base64
from hashlib import sha256
import io
import json
from pathlib import Path
import platform
import subprocess
from zipfile import ZipFile
import zlib

from suanlin.business import run


def verify_zip(packed):
    with ZipFile(io.BytesIO(packed)) as archive:
        if archive.namelist() != ['redacted.txt']:
            raise ValueError('ZIP member mismatch')
        raw = archive.read('redacted.txt')
    if raw != 'phone=[已脱敏] email=[已脱敏]\n'.encode():
        raise ValueError('Unexpected redaction')
    return raw


def snapshot():
    fixture = 'phone=13800000000 email=test@example.org\n'
    data = run({'kind': 'archive', 'input': {'files': [{'name': 'demo.txt', 'text': fixture}]}})
    packed = base64.b64decode(data['artifact_base64'], validate=True)
    raw = verify_zip(packed)
    if (sha256(raw).hexdigest() != data['summary']['content_sha256']
            or sha256(packed).hexdigest() != data['summary']['archive_sha256']):
        raise ValueError('Digest mismatch')
    spec = {'kind': 'archive', 'seed': 2030, 'units': 10000}
    root = Path(__file__).resolve().parents[1]
    revision = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=root, text=True).strip()
    return dict(commit=revision, python=platform.python_version(), zlib=zlib.ZLIB_RUNTIME_VERSION,
                fixture=sha256(fixture.encode()).hexdigest(), spec=spec,
                synthetic=run(spec)['summary'], zip=data['summary'])


def compare(left, right):
    if (left['fixture'], left['spec']) != (right['fixture'], right['spec']):
        raise ValueError('Inputs differ')
    result = {}
    for kind in ('synthetic', 'zip'):
        a, b = left[kind], right[kind]
        content = ['content_sha256', 'records', 'uncompressed_bytes']
        if kind == 'zip':
            content.extend(['filename', 'redactions', 'redacted_count'])
        result[kind] = dict(content_equal=all(a[key] == b[key] for key in content),
                            bytes_equal=a['archive_sha256'] == b['archive_sha256'])
        if not result[kind]['content_equal']:
            raise ValueError(f'{kind} content mismatch')
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--compare', nargs=2, type=Path)
    args = parser.parse_args()
    report = (compare(*(json.loads(p.read_text(encoding='utf8')) for p in args.compare))
              if args.compare else snapshot())
    text = json.dumps(report, indent=2)
    if args.output:
        args.output.write_text(text + '\n', encoding='utf8')
    print(text)
