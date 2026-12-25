"""Apply the release only to the measured 1.0 files, never to a floating backend."""
import hashlib
import importlib.util
import json
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
BASE = {p: digest for p, digest in json.loads((HERE.parent / 'ali-1224' / 'manifest.json').read_bytes()).items()
        if p in ('reception_v3/consultation.py', 'reception_v3/runtime.py')}
BASE['reception_v3/service.py'] = '8443bdf964b22fb2f23f27f7ab115c95aceb5bbd3fa53b1489d07aa3b6fa963c'


def build(source, target):
    data = {p: (Path(source) / p).read_bytes() for p in BASE}
    if len(BASE) != 3 or any(hashlib.sha256(buf).hexdigest() != BASE[p] for p, buf in data.items()):
        raise RuntimeError('Unexpected 1.0 baseline')
    files = {p: raw.decode('utf-8') for p, raw in data.items()}
    for module in ('scenic', 'answers', 'visual'):
        spec = importlib.util.spec_from_file_location('ali25_' + module, HERE / (module + '.py'))
        obj = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(obj)
        obj.patch(files)
    if set(files) != set(BASE):
        raise RuntimeError('Unexpected files')
    for p, text in files.items():
        compile(text, p, 'exec')
    for p, text in files.items():
        dest = Path(target) / p
        dest.parent.mkdir(exist_ok=True, parents=True)
        dest.write_bytes(text.encode('utf-8'))
    return {p: hashlib.sha256(s.encode('utf-8')).hexdigest() for p, s in files.items()}


if __name__ == '__main__':
    print(json.dumps(build(*map(Path, sys.argv[1:])), sort_keys=True))
