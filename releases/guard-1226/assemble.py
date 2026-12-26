"""Build and verify the pinned worker overlay without changing the shared source."""
from pathlib import Path
import hashlib
import json
import os
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent


def sha(data):
    return hashlib.sha256(data).hexdigest()


def build(source, dest):
    if not __debug__ or dest.exists():
        raise ValueError('Fresh build directory and assertions required')
    baseline = json.loads((HERE/'baseline.json').read_bytes())
    expected = json.loads((HERE/'manifest.json').read_bytes())
    assert set(baseline) == set(expected)
    patch = HERE/'runtime.patch'
    with tempfile.TemporaryDirectory() as tmp:
        ws = Path(tmp)
        for filename, digest in baseline.items():
            src = source / filename
            assert src.resolve().is_relative_to(source.resolve())
            data = src.read_bytes()
            assert sha(data) == digest, filename
            out = ws / filename
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(data.replace(b'\r\n', b'\n'))
        env = {k:v for k,v in os.environ.items() if not k.startswith('GIT_')}
        for mode in (['--check'], []):
            subprocess.run(['git','-c','core.autocrlf=false','apply','--whitespace=nowarn',
                            *mode,str(patch)], cwd=ws, check=True, env=env, timeout=25)
        result = {p.relative_to(ws).as_posix():sha(p.read_bytes())
                  for p in ws.rglob('*') if p.is_file()}
        assert result == expected, 'worker overlay hash mismatch'
        for filename in expected:
            data = (ws/filename).read_bytes()
            compile(data,filename,'exec')
            out = dest / filename
            out.parent.mkdir(parents=True, exist_ok=True)
            with out.open('xb') as f:
                f.write(data)
            assert sha(out.read_bytes()) == expected[filename]
    return result


if __name__ == '__main__':
    print('Verified',len(build(*map(Path,sys.argv[1:]))),'worker files')
