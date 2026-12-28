"""Run one independent suite on the prepared, hash-checked 1.0 worker.

Usage: python -B -X utf8 releases/focus-1228/winter/run_history.py {1017,1025,current}
1017 always preserves the original return code and output, including failures.
"""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
WORK = ROOT / 'tmp/ready-1228'
MANIFEST = WORK / 'next-manifest.json'
SUITES = {'1017': ('test_winter_spring_20261017.py', 35),
          '1025': ('test_business_feedback_20261025.py', 9),
          'current': ('contract_1017.py', 35)}
ORIGINAL = {'1017': '22a5cc5702c276e5f568bf6e0e7af555200bf18884b2a50a9dfc6635c56a205e',
            '1025': '7e584fdebff7f3af534a7d1f202c06dde551407479fd08f9e0dcca4595dcdc1a'}


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('suite', choices=SUITES)
    args = parser.parse_args()
    stamp = digest(MANIFEST)
    worker = WORK / 'hist' / stamp[:12]
    snapshot = json.loads((worker / 'tested.json').read_bytes())
    out = WORK / 'winter'
    out.mkdir(exist_ok=True)

    def check(base):
        assert stamp == digest(MANIFEST)
        for name, expected in snapshot.items():
            assert digest(base / name) == digest(WORK / 'candidate' / name) == expected, name
        for name, expected in json.loads(MANIFEST.read_bytes()).items():
            assert digest(base / 'backend/app' / name) == expected, name
        for key, expected in ORIGINAL.items():
            assert digest(base / 'backend/tests' / SUITES[key][0]) == expected, key

    check(worker)
    name, count = SUITES[args.suite]
    with TemporaryDirectory(dir=out) as td:
        base = Path(td)
        for d in ('backend', 'data'):
            shutil.copytree(worker / d, base / d)
        shutil.copyfile(worker / 'verbose.py', base / 'verbose.py')
        if args.suite == 'current':
            shutil.copyfile(HERE / name, base / 'backend/tests' / name)
        check(base)
        result = subprocess.run([sys.executable, '-B', '-X', 'utf8', str(base / 'verbose.py'),
                                 '-vv', 'tests/' + name], cwd=ROOT, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, timeout=300,
                                env={**os.environ, 'PYTEST_DISABLE_PLUGIN_AUTOLOAD': '1'})
        log = out / f'{stamp[:12]}-{args.suite}.log'
        log.write_bytes(result.stdout)
        check(worker)
        summary = result.stdout.decode('utf8', errors='replace').strip().splitlines()[-1]
        print(stamp, args.suite, summary, 'log:', log, digest(log), flush=True)
        if result.returncode:
            return result.returncode
        if not re.search(fr'^(?:=+ )?{count} passed(?:, \d+ warnings?)? in ', summary):
            raise RuntimeError('incomplete winter suite')
        return 0


if __name__ == '__main__':
    sys.exit(main())
