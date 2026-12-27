"""Build a new worker-only tree from verified incumbent bytes. No rollout or DB access."""
import argparse
import ast
from hashlib import sha256
import json
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]
BASE_REV = '00707cacc0b0983fbae6cce75ab3dbc1383be7c9'
BASE_SHA = '243b9a8b965ea3a411e14fdb56ee3e557766d35cf86bfa9d4baeb811d7546e1b'
STAGE_REV = 'f3b5af977e0f113c3ac3a4a29497d2966de98052'
STAGE_SHA = '0304a51d1650bd8435644aa56b8a147caf90850d6460844e08e34bd0cbc91360'
QUOTE_REV = '9e2cbb0f1f273ca24e64e895cec4fd7d619c9c04'
QUOTE_SHA = '02cd85c2ea6b80e4cd6ae9415c1c9c31eb8da437cf92eda60dc73735e23347d8'
MONTH_REV = 'fd6285ae48c79bc7c2b6142c6e93eaa1328fbbf9'
MONTH_SHA = '9590b0b79a83759258002c9d56cd115c97a8eea7dfc0b8d2067bb9b872c85907'
ADVISOR_REV = 'd680c17fe52f7079042d43c395bcb07cba2aed68'
ADVISOR_SHA = '4052d298c974ef79762c8bc66f6fa7cdd15c7f551bde6148bcccfbc8535c510f'
# d2b93b6 records the successful second cutover. The first guard handoff
# (d3af281f) rolled back to ADVISOR_REV and is deliberately not admitted.
GUARD_REV = '57cb22984fd7d7e936fbaf4f13ea8a6834dfe149'
GUARD_SHA = '10db9c5957e2e7b0982c9e2e0287523d5d78b402aa7d29eb12f3574c6a42b0f8'
# Earlier releases are for reproduction only. Live use needs a separate host check.
INCUMBENTS = {BASE_SHA: BASE_REV, STAGE_SHA: STAGE_REV, QUOTE_SHA: QUOTE_REV, MONTH_SHA: MONTH_REV,
              ADVISOR_SHA: ADVISOR_REV, GUARD_SHA: GUARD_REV}
ASSETS = ('communication-styles.json', 'market-previews.json', 'peach-quotes-en.json')
CANDIDATE_CATALOG = 'market-candidates-20261226.json'


def digest(data):
    return sha256(data).hexdigest()


def identify(hashes):
    fingerprint = digest(json.dumps(hashes, sort_keys=True).encode())
    if len(hashes) != 115 or fingerprint not in INCUMBENTS:
        raise ValueError('incumbent drift: verify active release and review hooks')
    return INCUMBENTS[fingerprint], fingerprint


def write(dest, text):
    if dest.suffix == '.py':
        compile(text, dest.name, 'exec')
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(text.replace('\r\n', '\n').encode('utf8'))


def once(text, old, new):
    if text.count(old) != 1:
        raise ValueError('incumbent hook mismatch: ' + old[:65])
    return text.replace(old, new)


def ig_hooks(text):
    # Only the two exits after _ig_revoke has replaced a matching incoming
    # message. Webhook, mirror reconciliation and remote pre-send share them.
    text = once(text, '    if not current:\n        return False\n    row.generation += 1',
                '    if not current:\n        return _ig_recalled(db, row, mid, current=False)\n    row.generation += 1')
    return once(text, '    service.save(row, value)\n    return True\n\n\ndef reconcile_ig_recalls(',
                '''    service.save(row, value)
    return _ig_recalled(db, row, mid, current=True)


def _ig_recalled(db, row, mid, *, current):
    if row.engine_version == 'pilot3' and row.environment == 'live':
        from app.pilot import after_ig_recall
        after_ig_recall(db, row, mid, current=current)
        return True  # Block a pilot send even if an older input was recalled.
    return current


def reconcile_ig_recalls(''')


def guard_ig_hooks(text):
    # Guard decides dependencies and generation changes for both lanes. Record
    # the pilot-only evidence before _ig_forget removes structured references.
    forget = '    _ig_forget(row, original, withdrawn, changes)\n'
    text = once(text, forget,
                "    group_recalled = _ig_mentions((row.memory or {}).get('group_type_evidence'), withdrawn)\n"
                + forget)
    text = once(text, '    if not (current or cancelled or inflight):\n        service.save(row, value)\n        return True',
                '    if not (current or cancelled or inflight):\n'
                '        return _ig_recalled(row, value, withdrawn, group_recalled)')
    return once(text, '    service.save(row, value)\n    return True\n\n\ndef reconcile_ig_recalls(',
                '''    return _ig_recalled(row, value, withdrawn, group_recalled)


def _ig_recalled(row, value, withdrawn, group_recalled):
    if row.engine_version == 'pilot3' and row.environment == 'live':
        from app.pilot import after_guard_ig_recall
        after_guard_ig_recall(row, value, withdrawn, group_recalled=group_recalled)
    else:
        service.save(row, value)
    return True


def reconcile_ig_recalls(''')


def glue(rel, text, revision):
    # All edits are gated by the complete, previously measured worker digest.
    if rel == 'live_reply_worker.py':
        return once(text, 'from app.reception_v3.worker import Scheduler',
                    'from app.pilot_worker import Scheduler')
    if rel == 'live_reply.py':
        call = ("accept(db,state,message, created=(context.get('conversation') or {}).get('created_at')\n"
                "                       if context.get('new_message') else None)")
        text = once(text, '                accept(db,state,message)', '                ' + call)
        # Don't activate the incumbent or resume a pending hand-back on a
        # dedicated page. Preserve the ordinary mirror transaction.
        return once(text, '        if incoming and current:\n',
                    '        from app.pilot import protected_input\n'
                    '        if protected_input(db, state, message, event, context, incoming=incoming,\n'
                    "                           current=current, armed_at=policy.get('armed_at')):\n"
                    "            event.status,event.processed_at='live_observed',utcnow()\n"
                    '            db.commit()\n'
                    '            return\n'
                    '        if incoming and current:\n')
    if rel == 'reception_v3/worker.py':
        return once(text, 'if not row or row.environment != environment:',
                    "if not row or row.environment != environment or row.engine_version != 'v3':\n"
                    "                    return\n"
                    "                from app.pilot_market import stop_incumbent\n"
                    "                if stop_incumbent(db, row):\n"
                    "                    db.commit()")
    if rel != 'reception_v3/live.py':
        return text
    header = 'def accept(db, conversation, message):\n'
    if revision in (ADVISOR_REV, GUARD_REV):
        header += '    if ig_tombstone(conversation, message):\n        return\n'
        text = guard_ig_hooks(text) if revision == GUARD_REV else ig_hooks(text)
    permission = ('    if not permitted(db, conversation):\n'
                  '        return\n'
                  '    row = session_for(db, conversation.id)\n')
    text = once(text, header + permission, header.replace('message):', 'message, *, created=None):', 1) +
                '    from app import pilot, pilot_market\n'
                '    row = session_for(db, conversation.id)\n'
                '    dedicated = pilot_market.reserved(db, conversation, row)\n'
                '    if not dedicated and not permitted(db, conversation):\n'
                '        return\n'
                '    if pilot.route(db, conversation, message, row, created) or dedicated:\n'
                '        return\n')
    check = '    row = session_for(db, conversation.id)\n    if waiting(row):\n'
    text = once(text, check, '    row = session_for(db, conversation.id)\n'
                '    from app.pilot_market import reserved\n'
                "    if row and row.engine_version == 'v3' and reserved(db, conversation, row):\n"
                '        return False\n'
                '    if waiting(row):\n')
    text = once(text, '    if record_advisor_supplement(db, conversation, message):',
                "    pilot_owned = bool(row and row.engine_version == 'pilot3')\n"
                "    if pilot_owned:\n"
                "        row.controls = {**row.controls, 'pilot_retired': 'human_reply', 'auto_followup_paused': True,\n"
                "                        'human_followup': {'enabled': False}}\n"
                '    if not pilot_owned and record_advisor_supplement(db, conversation, message):')
    text = once(text, '    if advisor_replied(db, conversation, session_for(db, conversation.id), message):',
                '    if not pilot_owned and advisor_replied(db, conversation, session_for(db, conversation.id), message):')
    text = once(text, '    automatic_return(db, conversation, row, message)',
                '    if not pilot_owned:\n        automatic_return(db, conversation, row, message)')
    text = once(text, 'def return_by_ai_label(db, conversation):\n',
                "def return_by_ai_label(db, conversation):\n"
                "    owned = session_for(db, conversation.id)\n"
                "    from app.pilot_market import reserved\n"
                "    if reserved(db, conversation, owned):\n"
                "        return False\n"
                "    if owned and owned.engine_version == 'pilot3' and owned.controls.get('pilot_retired'):\n"
                "        return False\n")
    text = once(text, '        submission_started = True\n',
                '        if pilot_market.revoke_intent(db, row, part, out):\n'
                '            return\n'
                '        submission_started = True\n')
    return once(text, '    """Persist submission intent before HTTP. Unknown results never auto-repeat."""',
                "    if row.environment != 'live' or row.engine_version != 'v3':\n        return\n"
                "    from app import pilot_market\n"
                "    if pilot_market.stop_incumbent(db, row):\n"
                "        db.commit()\n"
                "        return")


def qualify(text):
    # Only rewrite absolute Python import statements. Do not rename stable
    # persisted protocol fields, tool keys, log labels or prompt text.
    for old, new in [('app.reception_v3', 'app.reception_pilot'),
                     ('app.model_transport', 'app.reception_pilot.model_transport'),
                     ('app.config', 'app.reception_pilot.pilot_config')]:
        text = re.sub(r'(?m)^([ \t]*from )' + re.escape(old) + r'(?=[. ])', r'\g<1>' + new, text)
    for node in ast.walk(ast.parse(text)):
        if isinstance(node, ast.ImportFrom):
            if (node.module or '').startswith(('app.reception_v3', 'app.model_transport', 'app.config')) or (
                    node.module == 'app' and any(a.name in ('reception_v3', 'model_transport', 'config') for a in node.names)):
                raise ValueError('unqualified import: ' + ast.unparse(node))
        if isinstance(node, ast.Import) and any(a.name.startswith(('app.reception_v3', 'app.model_transport', 'app.config'))
                                                for a in node.names):
            raise ValueError('unqualified import: ' + ast.unparse(node))
    return text


def assemble(base, target):
    if Path(base).absolute().as_posix().startswith('/proc/'):
        raise ValueError('use a verified snapshot, not a process mount namespace')
    base, target = Path(base).resolve(), Path(target).resolve()
    if target.exists() or target.is_relative_to(base):
        raise ValueError('output must be a new isolated directory')
    inputs = {}
    for f in sorted(base.rglob('*')):
        if not f.is_file() or '__pycache__' in f.parts or f.suffix == '.pyc':
            continue
        if not f.resolve().is_relative_to(base):
            raise ValueError('unexpected link')
        inputs[f.relative_to(base).as_posix()] = f.read_bytes().replace(b'\r\n', b'\n')
    hashes = {key: digest(data) for key, data in inputs.items()}
    revision, fingerprint = identify(hashes)
    target.mkdir(parents=True, exist_ok=False)
    app, src = target / 'backend/app', ROOT / 'backend/app'
    changed = []
    for rel, data in inputs.items():
        text = glue(rel, data.decode('utf8'), revision)
        if text.encode('utf8') != data:
            changed.append(rel)
        write(app / rel, text)
    for name in ('pilot.py', 'pilot_control.py', 'pilot_worker.py', 'pilot_market.py'):
        write(app / name, (src / name).read_text('utf8'))
    dest = app / 'reception_pilot'
    for f in sorted((src / 'reception_v3').rglob('*')):
        if not f.is_file() or f.suffix not in ('.md', '.py'):
            continue
        relative = f.relative_to(src / 'reception_v3')
        text = f.read_text('utf8')
        if f.suffix == '.py':
            text = qualify(text)
        if relative.as_posix() == '__init__.py':
            text = once(text, "LIVE_ENGINE = 'v3'", "LIVE_ENGINE = 'pilot3'")
        write(dest / relative, text)
    write(dest / 'model_transport.py', qualify((src / 'model_transport.py').read_text('utf8')))
    write(dest / 'pilot_config.py', 'from app.config import settings as base\n'
          'settings = base.model_copy(update={"reception_route_understanding_enabled": False,\n'
          '                                   "gemini_fallback_enabled": False,\n'
          '                                   "customer_image_vision_enabled": False})\n')
    # Bind each market to the catalog that declared it. Unrelated markets
    # keep using their own reviewed file if the extra edition is unavailable.
    asset_hashes = {}
    market_files = {}
    for name in (*ASSETS, CANDIDATE_CATALOG):
        rel = Path('data/knowledge/china2go') / name
        if name == CANDIDATE_CATALOG and not (ROOT / rel).exists():
            continue
        text = (ROOT / rel).read_text('utf8')
        data = json.loads(text)
        if name in ('market-previews.json', CANDIDATE_CATALOG):
            for market in data.get('markets', {}):
                if market in market_files:
                    raise ValueError('duplicate market catalog entry')
                market_files[market] = name
        write(target / rel, text)
        asset_hashes[name] = digest((target / rel).read_bytes())
    # release_id covers the candidate package. Bind the shared dispatcher,
    # incumbent hooks and catalog inputs to the same admission token.
    shared = {p.relative_to(target).as_posix(): digest(p.read_bytes())
              for p in sorted(target.rglob('*')) if p.is_file() and not p.is_relative_to(dest)}
    write(dest / 'build_identity.py',
          'SHARED_DIGEST = ' + repr(digest(json.dumps(shared, sort_keys=True).encode())) + '\n'
          + 'MARKET_ASSETS = ' + repr(asset_hashes) + '\n'
          + 'MARKET_FILES = ' + repr(market_files) + '\n')
    files = {p.relative_to(target).as_posix(): digest(p.read_bytes())
             for p in sorted(target.rglob('*')) if p.is_file()}
    receipt = dict(incumbent_revision=revision, incumbent_sha=fingerprint, incumbent_files=len(inputs), hooks=changed,
                   output_sha=digest(json.dumps(files, sort_keys=True).encode()), files=files)
    write(target / 'worker-manifest.json', json.dumps(receipt, indent=2, sort_keys=True) + '\n')
    return receipt


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('incumbent_app', type=Path)
    parser.add_argument('target', type=Path)
    args = parser.parse_args()
    result = assemble(args.incumbent_app, args.target)
    print(json.dumps({k: v for k, v in result.items() if k != 'files'}))
