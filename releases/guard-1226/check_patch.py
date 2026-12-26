"""Reproduce both overlays from the previous assembled worker and check tests byte-for-byte."""
import hashlib
from pathlib import Path
import os
import subprocess
import tempfile

from assemble import build, HERE

ROOT = HERE.parents[1]
OLD = ROOT / 'tmp/advisor-1226/candidate'
NEW = ROOT / 'tmp/guard-1226/candidate'


def verify():
    if not __debug__:
        raise RuntimeError('assertions required')
    with tempfile.TemporaryDirectory() as td:
        work = Path(td)
        runtime = build(OLD/'backend/app', work/'app')
        for name, expected in runtime.items():
            assert hashlib.sha256((NEW/'backend/app'/name).read_bytes()).hexdigest() == expected
        changed = set()
        for old in (OLD/'backend/tests').rglob('*.py'):
            name = old.relative_to(OLD)
            if (NEW/name).read_bytes() != old.read_bytes():
                changed.add(name)
        for p in (NEW/'releases').rglob('*.py'):
            changed.add(p.relative_to(NEW))
        files = work/'fixtures'
        for name in changed:
            assert name.parts[:2] == ('backend', 'tests') or name.parts[0] == 'releases'
            source = (ROOT if name.parts[0] == 'releases' else OLD)/name
            dest = files/name
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(source.read_bytes().replace(b'\r\n',b'\n'))
        subprocess.run(['git','-c','core.autocrlf=false','apply','--whitespace=nowarn',
                        str(HERE/'tests.patch')], cwd=files, check=True, timeout=30,
                       env={k:v for k,v in os.environ.items() if not k.startswith('GIT_')})
        assert changed == {p.relative_to(files) for p in files.rglob('*') if p.is_file()}
        for name in changed:
            assert (files/name).read_bytes() == (NEW/name).read_bytes(), name
        print('Verified',len(runtime),'worker files and',len(changed),'test files')


if __name__ == '__main__':
    verify()
