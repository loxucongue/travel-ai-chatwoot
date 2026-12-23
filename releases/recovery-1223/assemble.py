"""Build only the four 1.0 worker overlays. Reject drift in any source file."""
from pathlib import Path
from hashlib import sha256
import json
import sys

HERE = Path(__file__).resolve().parent
BASE = {
    'reception_v3/service.py':'44b3b4507448099337dfaab7f27a0558c518c692aa7e0248f02f1524344ac569',
    'reception_v3/consultation.py':'9cef44cccec615e77509d25a7793bf8a97a599d6e8c7cb1badb5b170c326e6f7',
    'reception_v3/runtime.py':'4db28833e1be14c6ad0797e353be0ecccc3d17fc4a0913635ac1e536bebfef3a',
    'model_transport.py':'92dc2d2a9f5efc3989734f7599b19cd44e64987287744679c40414b2a469f95c',
}


def build(active, target):
    import rule_repair, parity, continuity
    transforms = [rule_repair.patch_service, continuity.patch_consultation, parity.patch_runtime,
                  lambda _: (HERE.parents[1]/'backend/app/model_transport.py').read_text('utf8')]
    assert active.resolve() != target.resolve()
    result = {}
    for (name, digest), patch in zip(BASE.items(), transforms, strict=True):
        src, dest = active/name, target/name
        assert sha256(src.read_bytes()).hexdigest() == digest, name
        new = patch(src.read_text('utf8')).replace('\r\n','\n').encode('utf8')
        compile(new, name, 'exec')
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(new)
        result[name] = sha256(new).hexdigest()
        assert result[name] != digest
    return result


if __name__ == '__main__':
    source, dest = (Path(p).resolve() for p in sys.argv[1:])
    assert dest.parts[-4:] == ('recovery-1223','candidate','backend','app')
    result = build(source,dest)
    (HERE/'manifest.json').write_text(json.dumps(result,sort_keys=True)+'\n',encoding='ascii')
    print(result)
