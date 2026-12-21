"""Reproduce the last worker exactly, then apply only two private bindings."""
from pathlib import Path
import hashlib
import runpy

HERE = Path(__file__).resolve().parent
CHANGES = {'reception_v3/service.py': 'service.new', 'notification_dispatch.py': 'notification_dispatch.new'}
SERVICE = 'a5f49d02858335c83ed6ff6536b13ee753a50e9cb7a38c95cee95a16d832c90c'
DISPATCH = '2a5878a86284b8dcb2db2f8a7a2e186b0f2ecbbd909fc7046c5a46f01741d7ef'


def previous_service():
    itinerary = runpy.run_path(str(HERE.parent/'itinerary-1218/build.py'))
    path = HERE.parent/'harbin-tw-20261213/payload/backend/app/reception_v3/service.py'
    previous = itinerary['update'](path.read_text(encoding='utf8')).replace(
        'from app.reception_v3.overview import first_look, overview_group, quote_for_preview',
        (itinerary['SRC']/'overview.py').read_text(encoding='utf8'))
    assert hashlib.sha256(previous.encode()).hexdigest() == SERVICE
    return previous


def update(source):
    def edit(old, new):
        nonlocal source
        assert source.count(old) == 1, old
        source = source.replace(old, new)
    # Run after normal message merging and lease acquisition. Commit only
    # inside the established generation, permission and revision checks.
    edit("            if event == 'intake_due':", """            gap, prefix = 'normal', []
            if (environment == 'live' and _gap_candidate(context)
                    and not row.controls.get('human_followup', {}).get('enabled')
                    and not any(m.get('status') == 'draft' for m in row.messages)
                    and context_notice_enabled(db, conversation)):
                gap, prefix = _gap_check(db, conversation, context)
            if gap in ('missing', 'unavailable', 'newer'):
                from app.reception_v3.runtime import Decision
                decision = Decision(action='wait', reason='context_' + gap).model_dump()
                logs, digest = [{'node':'messenger_context', 'status':gap}], bundle['digest']
            elif event == 'intake_due':""")
    edit('                decision, logs, digest = run_agent(context)', """                if prefix:
                    context = {**context, 'messages': prefix + context['messages'],
                               'state': {**context['state'], 'opening_started':True}}
                decision, logs, digest = run_agent(context)
                if prefix:
                    logs = [{'node':'messenger_context', 'status':'recovered'}] + logs""")
    anchor = "                    elif decision['action'] == 'queue' and context['state'].get('delivery_kind') == 'introduction' and state(row).get('delivery_kind') != 'introduction':"
    edit(anchor, """                    elif gap in ('missing', 'unavailable', 'newer'):
                        if gap != 'newer' and not context_notice(db, conversation):
                            # A label change or public answer can arrive while reading history.
                            run.status, run.error_code = 'cancelled', 'context_changed'
                        else:
                            run.status = 'completed'
                        _gap_hold(row, gap, context['messages'][-1]['id'])
""" + anchor)
    edit('                        apply_decision(db, row, run, bundle, decision)', """                        if prefix or state(row).get('context_notice'):
                            _gap_restore(row, context, prefix)
                            if prefix:
                                run.input_snapshot = context
                        apply_decision(db, row, run, bundle, decision)""")
    for f in ('context_gap.py', 'context_notice.py'):
        source += '\n\n' + (HERE/f).read_text(encoding='utf8')
    compile(source, 'service', 'exec')
    return source


def build(src):
    previous = previous_service()
    assert previous.encode() == Path('/opt/china2go-ai/releases/itinerary-86ded308/releases/itinerary-1218/service.new').read_bytes()
    dispatch = (src.parent/'notification_dispatch.py').read_bytes()
    assert hashlib.sha256(dispatch).hexdigest() == DISPATCH
    patch = runpy.run_path(str(HERE/'dispatch_patch.py'))['patch_context_dispatch']
    result = patch(dispatch.decode())
    compile(result, 'notification_dispatch', 'exec')
    (HERE/'service.new').write_bytes(update(previous).encode())
    (HERE/'notification_dispatch.new').write_bytes(result.encode())
