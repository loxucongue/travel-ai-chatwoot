"""Build a private AU worker from the exact running code and the four published market files."""
from hashlib import sha256
import json
from pathlib import Path
import shutil
import subprocess

HERE = Path(__file__).resolve().parent
INFO = json.loads((HERE/'release.json').read_bytes())
BASE = json.loads((HERE/'base.json').read_bytes())
MANIFEST = json.loads((HERE/'manifest.json').read_bytes())


def inventory(root):
    result = {}
    for path in root.rglob('*'):
        if path.is_symlink():
            raise ValueError('unexpected_symbolic_link')
        if path.is_file():
            result[path.relative_to(root).as_posix()] = sha256(path.read_bytes()).hexdigest()
        elif not path.is_dir():
            raise ValueError('unexpected_file_type')
    return result


def build(old_backend, bundle, target):
    if not __debug__:
        raise RuntimeError('assertions_required')
    old = old_backend/'app'
    assets = Path('data/knowledge/china2go')
    assert inventory(old) == BASE and inventory(bundle/assets) == INFO['assets_before']
    assert (BASE.keys() == MANIFEST.keys() and len(BASE) == 227 and
            sorted(k for k, v in MANIFEST.items() if BASE[k] != v) == INFO['changes'])
    assert all(k.startswith('reception_pilot/') or k == 'pilot_worker.py' for k in INFO['changes'])
    assert [k for k,v in INFO['assets_before'].items() if INFO['assets_after'][k] != v] == [
        'market-candidates-20261226.json']
    assert not target.exists() and not target.is_symlink()
    target.mkdir(parents=True)
    shutil.copytree(old, target/'backend/app')
    shutil.copytree(bundle/assets, target/assets)
    # No Git index, network operations or working tree in the build directory.
    for options in (['--check'], []):
        subprocess.run(['git','-c','core.autocrlf=false','apply','--whitespace=error-all',
                        '--unidiff-zero',*options,str(HERE/'worker.patch')], cwd=target,
                       timeout=25,check=True)
    assert inventory(target) == {**{'backend/app/'+k:v for k,v in MANIFEST.items()},
                                 **{assets.as_posix()+'/'+k:v for k,v in INFO['assets_after'].items()}}
    for file in (target/'backend/app').rglob('*.py'):
        compile(file.read_bytes(), str(file), 'exec')
    return len(MANIFEST)
