"""Build only the isolated China2Go 1.0 worker, against the exact Jiangnan app."""
from hashlib import sha256
from importlib.util import module_from_spec, spec_from_file_location
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parent


def inventory(app):
    files = {}
    for file in sorted(app.rglob('*')):
        if file.is_symlink():
            raise ValueError('unexpected link in application')
        if file.is_file() and '__pycache__' not in file.parts and file.suffix != '.pyc':
            files[file.relative_to(app).as_posix()] = sha256(file.read_bytes()).hexdigest()
    return files


def build(old_backend, new_backend):
    old, dst = Path(old_backend) / 'app', Path(new_backend) / 'app'
    before = json.loads((ROOT / 'base.json').read_bytes())
    if old.is_symlink() or inventory(old) != before:
        raise ValueError('incumbent application mismatch')
    if dst.is_symlink() or (dst.exists() and any(dst.iterdir())):
        raise ValueError('fresh candidate directory required')
    dst.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=dst.parent) as work:
        app = Path(work) / 'app'
        for name in before:
            file = app / name
            file.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(old / name, file)
        if inventory(app) != before:
            raise ValueError('incumbent changed during build')
        for area in ('winter', 'kora', 'picture'):
            spec = spec_from_file_location('worker_' + area, ROOT / area / 'overlay.py')
            module = module_from_spec(spec)
            spec.loader.exec_module(module)
            module.apply(app)
        for file in app.rglob('*.py'):
            compile(file.read_bytes(), str(file), 'exec')
        result = inventory(app)
        changed = {p for p in set(before) | set(result) if before.get(p) != result.get(p)}
        expected = {'reception_v3/' + n + '.py' for n in (
            'service', 'runtime', 'live', 'picture_preference', 'winter_offer', 'kora_completion')}
        if changed != expected or set(before) - set(result):
            raise ValueError('unexpected application diff ' + repr(changed))
        shutil.copytree(app, dst, dirs_exist_ok=True)
    if inventory(dst) != result:
        raise ValueError('candidate copy changed')
    return result
