"""Build the private worker from the verified AU f58db2c incumbent; no shared writes."""
from hashlib import sha256
import importlib.util
import json
from pathlib import Path
import shutil
import tempfile

ROOT = Path(__file__).resolve().parent
ROUTE = 'jiangnan_micro_5d'


def inventory(app):
    paths = sorted(p for p in app.rglob('*') if p.is_file() and '__pycache__' not in p.parts and p.suffix != '.pyc')
    if any(p.is_symlink() for p in paths):
        raise RuntimeError('unexpected application symlink')
    return {p.relative_to(app).as_posix(): sha256(p.read_bytes()).hexdigest() for p in paths}


def replace(path, old, new):
    src = path.read_bytes().decode('utf8')
    if src.count(old) != 1:
        raise ValueError(f'anchor drift: {path.name} {old[:60]}')
    src = src.replace(old, new)
    compile(src, str(path), 'exec')
    path.write_bytes(src.encode())


def build(old_backend, new_backend):
    old, dst = Path(old_backend) / 'app', Path(new_backend) / 'app'
    before = json.loads((ROOT/'base.json').read_bytes())
    if inventory(old) != before:
        raise ValueError('incumbent app drift')
    if dst.exists() and (dst.is_symlink() or any(dst.iterdir())):
        raise ValueError('fresh candidate directory required')
    dst.parent.mkdir(exist_ok=True, parents=True)
    with tempfile.TemporaryDirectory(dir=dst.parent, prefix='assembly-') as td:
        stage = Path(td)
        app = stage/'app'
        for rel in before:
            (app/rel).parent.mkdir(exist_ok=True,parents=True)
            shutil.copyfile(old/rel, app/rel)
        if inventory(app) != before:
            raise ValueError('base changed during assembly')
        source = ROOT/'product'
        pkg = stage/'data/route-packages'/ROUTE/'route-package.json'
        pkg.parent.mkdir(parents=True)
        shutil.copyfile(source/'route-package.json', pkg)
        spec = importlib.util.spec_from_file_location('jiangnan_overlay', ROOT/'fare/overlay.py')
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        mod.apply(stage)
        (app/'jiangnan').mkdir()
        shutil.copyfile(pkg, app/'jiangnan/route-package.json')
        reception = app/'reception_v3'
        skill = reception/'skills/jiangnan-micro-5d'
        skill.mkdir()
        shutil.copyfile(source/'SKILL.md',skill/'SKILL.md')
        shutil.copyfile(ROOT/'jiangnan.py', reception/'jiangnan.py')
        replace(app/'route_packages.py', '    for _, source in sources.values():',
            """    source = Path(__file__).resolve().parent / 'jiangnan/route-package.json'
    local = json.loads(source.read_bytes())
    route = local['route_variant']
    if route in sources:
        raise RoutePackageError('jiangnan_already_installed')
    sources[route] = (local['package_version'], source)
    for _, source in sources.values():""")
        replace(reception/'skills.py', 'from app.reception_config import get_reception_configuration',
                'from app.reception_v3.jiangnan import configuration as get_reception_configuration')
        replace(reception/'interaction_followup.py',"    return (f'原選線 route_variant={current}",
            """    if current == 'jiangnan_micro_5d':
        return ('江南五天：只問一個尚未問過的旅行偏好，直接用問句。'
                '前文介紹過的住宿、夜景或人數都不要再說一次。客人暫無計畫就等待。')
    return (f'原選線 route_variant={current}""")
        replace(reception/'service.py', "    text = scoped_text(group.get('text', ''), row.memory or {})",
            """    # On the Shanghai line the reply supplies its own introduction.
    text = '' if route == 'jiangnan_micro_5d' else scoped_text(group.get('text', ''), row.memory or {})""")
        replace(reception/'service.py', "    if route and route.startswith(('tibet_', 'peach_')):",
            "    if route == 'jiangnan_micro_5d' or (route and route.startswith(('tibet_', 'peach_'))):")
        replace(reception/'service.py', "            # Comparing routes may reference a different route's image without",
            """            # Do not let the catalog infer a TW product from an image outside its inbox.
            if key.startswith('jn5_') and 'jiangnan_micro_5d' not in bundle['routes']:
                raise DecisionContractError('message_asset_route_mismatch')
            # Comparing routes may reference a different route's image without""")
        replace(reception/'service.py', '        bundle = personalize_quotes(db, row, scope(db, row, compile_skills(db)))',
            """        from app.reception_v3 import jiangnan
        scoped = jiangnan.scope(db, row, scope(db, row, compile_skills(db)))
        bundle = personalize_quotes(db, row, scoped)""")
        replace(reception/'service.py', "        if 'harbin_tw_9d' not in bundle['routes']:",
            """        if jiangnan.ROUTE not in bundle['routes']:
            context['available_materials'] = [m for m in context['available_materials']
                if jiangnan.ROUTE not in m.get('routes', [])]
        if 'harbin_tw_9d' not in bundle['routes']:""")
        replace(reception/'service.py', '            route = advertisement_route(content, bundle[\'routes\'])',
            """            from app.reception_v3 import jiangnan
            route = advertisement_route(content, jiangnan.scope(db, row, bundle)['routes'])""")
        replace(reception/'service.py', "    value['followup_intervals'] = intervals\n    value['followup_settings'] = deepcopy(bundle['silence'])",
            """    if route == 'jiangnan_micro_5d' and run.input_snapshot.get('event') == 'customer_message':
        from app.reception_v3.jiangnan import pause_this_round
        if pause_this_round(row, decision):
            for field in ('interaction_round', 'interaction_pending', 'route_checkpoint',
                          'post_quote_pending', 'alternative_pending'):
                value.pop(field, None)
            value.update(appointment_pending=False, next_check_at=None, next_check_minutes=None)
    value['followup_intervals'] = intervals
    value['followup_settings'] = deepcopy(bundle['silence'])""")
        for p in app.rglob('*.py'):
            compile(p.read_bytes(), str(p), 'exec')
        shutil.copytree(app, dst, dirs_exist_ok=True)
    return inventory(dst)
