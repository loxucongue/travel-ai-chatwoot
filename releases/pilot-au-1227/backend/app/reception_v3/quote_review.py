"""Advisor tasks are attached to the failed run, never to the model's customer profile.

The session stays active for unrelated questions. A review can enqueue only a
freshly rendered catalogue quote. It cannot take a conversation from an agent.
"""
from datetime import date
from hashlib import sha256
from zoneinfo import ZoneInfo
import json
from types import SimpleNamespace

from sqlalchemy import case, select, update
from sqlalchemy.orm.exc import StaleDataError

from app.automation_models import AutomationRun
from app.models import ConversationState, MessageEvent, User, utcnow
from app.operations import allowed_inbox_ids, setting_value
from app.reception_v3 import markets, service
from app.reception_v3.followup_window import within_window
from app.reception_v3.party_quotes import scoped_period
from app.reception_v3.quotes import personalize_quotes
from app.reception_v3.runtime import Decision
from app.reception_v3.seasonal_quotes import departure_quote


KEY = 'quote_review'
ADVISOR = 'advisor_review'


def _service_field():
    """Existing single reviews keep their identity. A mixed turn has two owners."""
    trace = AutomationRun.trace
    return case((trace[ADVISOR]['kind'].as_string() == 'advisor', trace[ADVISOR]), else_=trace[KEY])


def _fingerprint(data):
    return sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def _basis(row):
    # Bind to the actual transcript and saved customer facts, not the worker
    # clock or session revision, which advance even without a new message.
    return _fingerprint([row.generation, row.controls.get('route_variant'), row.memory,
                         [m['id'] for m in row.messages if m.get('direction') == 'incoming'
                          and not m.get('private') and m.get('id')]])


def _scope(row, run):
    profile = row.memory or {}
    selected = row.controls.get('route_variant')
    conflicts = list(dict.fromkeys(log['conflict_product'] for log in run.trace.get('logs', [])
                                   if log.get('error_code') == 'party_quote_not_validated'
                                   and log.get('conflict_product')))
    route = conflicts[0] if len(conflicts) == 1 else '' if conflicts else selected
    check = profile.get('_departure_check') or {}
    if not isinstance(check, dict) or check.get('route') != route or check.get('origin') == 'query':
        check = {}
    from app.reception_v3 import fare_date_source
    inquiry = profile.get(fare_date_source.KEY)
    if inquiry and (row.controls.get('_market_release') or inquiry.get('window')):
        # Never prefill an old chosen day for a new, independently dated check.
        check = inquiry.get('window') or {}
        profile = {k: v for k, v in profile.items() if k not in ('departure_date_start', 'departure_date_end')}
    group = profile.get('group_type')
    return dict(route=route or '', products=conflicts, party_size=profile.get('party_size'),
                group_type=group if group in ('shared', 'private') else None,
                start_date=profile.get('departure_date_start') or check.get('start'),
                end_date=profile.get('departure_date_end') or check.get('end'))


def outstanding(db, row, *, limit=12):
    """Return grounded, still-open checks, never private notes or advisor decisions."""
    from app.reception_v3.advisor_checks import LABELS
    from app.reception_v3.reception_review import masked_questions

    field = _service_field()
    query = select(field).where(
        AutomationRun.session_id == row.id,
        field['kind'].as_string() == 'advisor',
        field['status'].as_string().in_(('pending', 'claimed')),
        field['inbox_binding_id'].as_integer().is_not_distinct_from(row.inbox_binding_id),
        field['conversation_state_id'].as_integer().is_not_distinct_from(row.conversation_state_id))
    if row.environment == 'live':
        conversation = db.get(ConversationState, row.conversation_state_id)
        if not conversation or conversation.inbox_binding_id != row.inbox_binding_id:
            return []
        query = query.where(field['team_id'].as_integer().is_not_distinct_from(conversation.team_id))
    sources = {m['id']: m for m in row.messages if m.get('id') and not m.get('private')
               and m.get('direction') == 'incoming'}
    items = []
    for task in db.scalars(query.order_by(AutomationRun.id.desc()).limit(limit)):
        for item in reversed(task['checks']):
            source = sources.get(item['message_id'])
            if not source or item['kind'] not in LABELS:
                continue
            if text := masked_questions(db, row, [source]):
                items.append(dict(item, question=text[0][:180], route=task['scope']['route']))
    # Keep the origin of each service and its most recent customer change.
    # All intervening details remain accessible to the advisor.
    grouped = {}
    for item in items:
        grouped.setdefault((item['route'], item['kind']), []).append(item)
    return ([group[0] for group in grouped.values()]
            + [group[-1] for group in grouped.values() if len(group) > 1])[:limit]


def register(db, row, run, *, checks=None):
    """Create once, in the same transaction as the reply or rejected quote."""
    slot = ADVISOR if checks and KEY in run.trace and run.trace[KEY].get('kind') != 'advisor' else KEY
    if slot in run.trace:
        return
    # A retry can have a different run id. The session's optimistic update
    # serializes the turn. Do not reopen a task already handled by an advisor.
    previous = db.scalar(select(AutomationRun.id).where(
        AutomationRun.session_id == row.id, AutomationRun.generation == run.generation,
        AutomationRun.id != run.id, AutomationRun.trace[KEY]['status'].as_string().is_not(None)))
    if previous:
        run.trace = {**run.trace, 'quote_review_run_id': previous}
        return
    now = utcnow()
    minutes = setting_value(db, 'handoff_policy', {'sla_minutes': 30}).get('sla_minutes')
    try:
        minutes = max(1, min(525600, int(minutes)))
    except (TypeError, ValueError):
        minutes = 30
    conversation = db.get(ConversationState, row.conversation_state_id) if row.environment == 'live' else None
    task = dict(version=1, status='pending', created_at=now, due_at=service.later(now, minutes * 60),
                basis=_basis(row), scope=_scope(row, run), claimant_id=None, history=[],
                inbox_binding_id=row.inbox_binding_id, conversation_state_id=row.conversation_state_id,
                team_id=conversation.team_id if conversation else None,
                customer_at=conversation.last_customer_message_at if conversation else None)
    if checks:
        task.update(kind='advisor', checks=checks)
    run.trace = {**run.trace, slot: task}
    if slot == KEY and row.environment == 'live' and row.engine_version == 'pilot3':
        from app.reception_v3 import pilot_advisor_inbox
        pilot_advisor_inbox.stage(db, row, run)


def unanswered(db, row, run, context):
    """Escalate an unanswered turn, not the owner or a rejected contact proposal.

    The server supplies the task kind and verified message ids. A model cannot
    enqueue market checks, supply the answer or enable external contact. The
    original question remains buffered, including after administrative closure.
    """
    from app.reception_v3.contact_policy import fresh_questions

    live = {m['id']: m for m in service.pending_questions(row)
            if m.get('id') and m.get('direction') == 'incoming' and not m.get('private')
            and m.get('status') not in ('deleted', 'withdrawn', 'cancelled', 'failed')}
    if row.environment == 'live' and row.engine_version == 'pilot3':
        from app import pilot
        if not pilot.task_owned(db, row):
            return False
        for key in pilot.withdrawn_inputs(db, row):
            live.pop(key, None)
    fresh = {q.get('id') for q in fresh_questions(context)
             if q.get('id') in live and q.get('content') and q['content'] == live[q['id']].get('content')
             and q.get('status') not in ('withdrawn', 'deleted')}
    checks = [dict(kind='service', message_id=key) for key in live if key in fresh]
    if not checks or KEY in run.trace or ADVISOR in run.trace:
        return False
    register(db, row, run, checks=checks)
    task = run.trace.get(KEY)
    if not task or task.get('checks') != checks:
        return False
    run.trace = {**run.trace, KEY: dict(task, original_channel_only=True)}
    return True


def pending_answer_ids(db, sessions):
    """Non-sending tasks with no draft must remain visible in pilot status."""
    from app import pilot

    ids = {row.id: row for row in sessions if row.conversation_state_id}
    if not ids:
        return []
    task = AutomationRun.trace[KEY]
    current = select(AutomationRun.session_id, task).where(
        AutomationRun.session_id.in_(ids.keys()), task['original_channel_only'].as_boolean().is_(True),
        task['status'].as_string().in_(('pending', 'claimed')))
    pending = set()
    for session_id, record in db.execute(current):
        row = ids[session_id]
        if (record.get('inbox_binding_id') != row.inbox_binding_id
                or record.get('conversation_state_id') != row.conversation_state_id):
            continue
        conversation = db.get(ConversationState, row.conversation_state_id)
        if (conversation and conversation.inbox_binding_id == row.inbox_binding_id
                and conversation.team_id == record.get('team_id') and pilot.task_owned(db, row)):
            pending.add(row.conversation_state_id)
    return sorted(pending)


def register_checks(db, row, run, decision, value):
    if (decision.get('action') != 'reply'
            or decision.get('company_inquiry') or decision.get('start_introduction')
            or not decision.get('messages')):
        return
    save_checks(db, row, run, decision.get('pending_checks'), value)


def save_checks(db, row, run, checks, value):
    """Save only service references. A rejected monetary answer is never reused."""
    from app.reception_v3.advisor_checks import eligible

    if not checks or value.get('handoff') or row.controls.get('human') or value.get('opt_out'):
        return
    items = eligible(run.input_snapshot, checks)
    previous = {(x['message_id'], x['kind']) for x in run.input_snapshot.get('open_checks', [])}
    # The same words can refer to different itineraries. Only reuse an
    # explicit source, never deduplicate on wording alone.
    new = [x for x in items if (x['message_id'], x['kind']) not in previous]
    if new:
        if not _extend_open(db, row, run, new):
            register(db, row, run, checks=new)
        value['has_advisor_checks'] = True


def _extend_open(db, row, run, additions):
    """Keep one open dossier per team, session and route. No implicit closure.

    Preserve each customer source, including conflicting dates. A changed
    revision invalidates a stale advisor action without releasing their claim.
    """
    field = _service_field()
    route = _scope(row, run)['route']
    query = select(AutomationRun.id, AutomationRun.trace).where(
        AutomationRun.session_id == row.id, AutomationRun.id != run.id,
        field['kind'].as_string() == 'advisor',
        field['status'].as_string().in_(('pending', 'claimed')),
        field['scope']['route'].as_string() == route,
        field['inbox_binding_id'].as_integer().is_not_distinct_from(row.inbox_binding_id),
        field['conversation_state_id'].as_integer().is_not_distinct_from(row.conversation_state_id))
    if row.environment == 'live':
        conversation = db.get(ConversationState, row.conversation_state_id)
        if not conversation or row.inbox_binding_id != conversation.inbox_binding_id:
            return False
        query = query.where(field['team_id'].as_integer().is_not_distinct_from(conversation.team_id))
    current = db.execute(query.order_by(AutomationRun.id.desc()).limit(1)).first()
    if not current:
        return False
    key, trace = current
    slot = ADVISOR if ADVISOR in trace else KEY
    task = trace[slot]
    extra = [x for x in additions if x not in task['checks']]
    if extra:
        revised = dict(task, checks=task['checks'] + extra, version=task['version'] + 1,
                       history=[*task['history'], dict(action='updated', at=utcnow())])
        changed = db.execute(update(AutomationRun).where(
            AutomationRun.id == key, field['version'].as_integer() == task['version'],
            AutomationRun.trace == trace,
        ).values(trace={**trace, slot: revised}).execution_options(synchronize_session=False))
        if changed.rowcount != 1:
            raise StaleDataError('advisor_check_updated')
        original = db.get(AutomationRun, key)
        db.expire(original, ['trace'])
    run.trace = {**run.trace, 'quote_review_run_id': key, 'advisor_check_updates': [x['kind'] for x in extra]}
    return True


def blocker(db, row, task, *, delivering=False):
    value = service.state(row)
    if (value.get('handoff') or row.controls.get('human') or value.get('company_handoff_pending')
            or row.controls.get('human_followup', {}).get('enabled')):
        return '当前由人工接待'
    if value.get('opt_out') or value.get('await_customer') or row.controls.get('auto_followup_paused'):
        return '客户要求暂停联系'
    if row.controls.get('simulation', {}).get('status') != 'running':
        return '接待已暂停'
    if task['basis'] != _basis(row) or value.get('pending_event'):
        return '已有新消息或咨询条件已变化'
    if not delivering and any(m.get('status') == 'draft' for m in row.messages):
        return '已有答复正在发送'
    latest = next((m for m in reversed(row.messages)
                   if m.get('direction') == 'incoming' and not m.get('private')), {})
    if row.environment == 'live':
        from app.reception_v3 import live
        from app.history_sync import message_timestamp
        conversation = db.get(ConversationState, row.conversation_state_id)
        if (not conversation or conversation.status != 'open' or conversation.ai_engine_version != 'v3'
                or conversation.inbox_binding_id != task['inbox_binding_id']
                or conversation.team_id != task['team_id']
                or conversation.last_customer_message_at != task['customer_at']
                or not live.permitted(db, conversation)):
            return '会话归属、消息或发送权限已变化'
        # An inbound webhook can have been persisted before AI acceptance.
        newest = db.scalar(select(MessageEvent.chatwoot_message_id).where(
            MessageEvent.conversation_state_id == conversation.id, MessageEvent.direction == 'incoming',
            MessageEvent.private.is_(False)).order_by(MessageEvent.chatwoot_message_id.desc()).limit(1))
        if newest is None or latest.get('id') != f'cw-{newest}':
            return '请先处理最新客户消息'
        last = conversation.last_customer_message_at
        allowed = within_window(message_timestamp(last) if last else None, utcnow())
    else:
        allowed = within_window(latest.get('created_at'), row.virtual_now)
    return '' if allowed else '已超过可回复时间'


def check(db, row, task, inputs):
    """Render using existing execution controls. Caller can never supply a price or script."""
    def unavailable(reason):
        return {'status': 'advisor', 'reason': reason}, [], None

    route = task['scope']['route']
    if not route or task['basis'] != _basis(row):
        return unavailable('线路未确定，或原咨询条件已变化。')
    profile = row.memory or {}
    if (route != row.controls.get('route_variant') or
            profile.get('discussion_route') and profile['discussion_route'] != route):
        return unavailable('正在比较其他线路，请顾问先确认报价对象。')
    count, group, start = (inputs[k] for k in ('party_size', 'group_type', 'start_date'))
    if not count or not group:
        return unavailable('请核实人数和团型。')
    scope = task['scope']
    if (scope['party_size'] and count != scope['party_size']
            or scope['group_type'] and group != scope['group_type']
            or profile.get('party_size_range')):
        return unavailable('人数或团型与客户资料不一致，需人工确认。')
    if start:
        try:
            travel_date = date.fromisoformat(start)
        except (TypeError, ValueError):
            return unavailable('出发日期无效，请核对。')
        clock = utcnow() if row.environment == 'live' else row.virtual_now
        if travel_date < service.date(clock).astimezone(ZoneInfo('Asia/Shanghai')).date():
            return unavailable('出发日期已过，请确认新的日期。')
    if start and (scope['start_date'] and start < scope['start_date']
                  or scope['end_date'] and start > scope['end_date']
                  or scope['start_date'] and not scope['end_date'] and start != scope['start_date']):
        return unavailable('日期不在已确认的范围内。')
    try:
        bundle = personalize_quotes(db, row, markets.for_session(db, row, service.compile_skills(db)))
        markets.validate_session(db, row, bundle)
    except ValueError:
        return unavailable('入口或已审核产品范围已变化，请人工核实。')
    spec = bundle['routes'].get(route, {})
    checked = []
    if spec.get('seasonal_pricing') or spec.get('departure_availability'):
        if not start:
            return unavailable('请先确认出发日期。')
        result = departure_quote(bundle, route, start, start, row.virtual_now, party_size=count,
                                 group_type=group, traveler_profile=profile)
        if result.get('status') != 'quoted' and (spec.get('seasonal_pricing') or result['status'] != 'not_seasonal'):
            return unavailable(result.get('reason') or '当前日期无法核价。')
        if spec.get('seasonal_pricing'):
            window = dict(route=route, start=start, end=start, party_size=count, group_type=group)
            scoped_period(dict(skills=bundle, profile=profile), route, result, checked, window=window)
            if len(checked) != 1:
                return unavailable('没有唯一有效的分季报价模板。')
            script_id = checked[0]['script_id']
            amount = result.get('price_cny')
    if not checked:
        if not spec.get('party_pricing') or not spec.get('party_pricing_enabled', True):
            return unavailable('没有可自动核实的价表，请顾问处理。')
        options = [s for s in spec.get('scripts', []) if s.get('status') == 'active'
                   and s.get('quote_group_type') == group and s.get('party_size_min') == count]
        if len(options) != 1:
            return unavailable('当前人数与团型无唯一有效价格。')
        script_id, amount = options[0]['id'], options[0].get('price_cny')
    if not amount:
        return unavailable('未核实金额，不能交给 AI 回复。')

    # Advisor input is a quote scenario, never an update to actual travellers.
    candidate = SimpleNamespace(**{key: getattr(row, key) for key in (
        'id', 'environment', 'owner_id', 'inbox_binding_id', 'conversation_state_id', 'generation',
        'virtual_now', 'controls', 'messages', 'mode')}, memory={**profile, 'party_size': count, 'group_type': group})
    decision = Decision(route_variant=route, messages=[
        dict(script_id=script_id, include_itinerary=False)]).model_dump()
    decision['_checked_seasonal_offers'] = checked
    try:
        _, parts = service.parts_for(db, candidate, bundle, decision)
    except ValueError:
        return unavailable('当前语言、客群或报价模板未通过交付校验。')
    if (not parts or not all(m.get('quote_template') and m.get('content')
                             and (m.get('party_quote') or m.get('seasonal_quotes')) for m in parts)):
        return unavailable('没有可安全交付的报价模板。')
    for part in parts:
        part.pop('post_quote_minutes', None)
    return dict(status='quoted', price_cny=amount, script_id=script_id), parts, _fingerprint(parts)


def enqueue(row, run, parts):
    value = service.state(row)
    ids = {m['id'] for m in run.input_snapshot.get('buffered_questions', []) if m.get('id')}
    pending = value.get('buffered_questions', [])
    value['answering_questions'] = [key for key in pending if key in ids]
    value['buffered_questions'] = [key for key in pending if key not in ids]
    value.update(next_check_at=None, next_check_minutes=None)
    for part in parts:
        part[KEY] = {'run_id': run.id}
    service.append_plan(row, value, parts, 'reply', 2, run.id)
    service.save(row, value)
    return value['delivery_plan_id']


def delivery_profile(db, row, part):
    """Revalidate right before delivery, even after release, opt-out or a new inbound."""
    run = db.get(AutomationRun, part[KEY]['run_id'])
    task = run.trace.get(KEY) if run and run.session_id == row.id else None
    if (not task or task['status'] != 'resolved' or task['plan_id'] != part.get('plan_id')
            or blocker(db, row, task, delivering=True)):
        return None
    advisor = db.get(User, task['claimant_id'], populate_existing=True)
    if not advisor or not advisor.active:
        return None
    allowed = allowed_inbox_ids(db, advisor)
    if ((allowed is not None and row.inbox_binding_id not in allowed)
            or task['inbox_binding_id'] != row.inbox_binding_id
            or row.environment == 'playground' and row.owner_id != advisor.id):
        return None
    quote, expected, digest = check(db, row, task, task['inputs'])
    if not digest or digest != task['digest'] or quote != task['quote']:
        return None
    # Bind the actual queue to the reviewed text and references, not just
    # two independently re-rendered copies of the same price table.
    plan = [m for m in row.messages if m.get('plan_id') == task['plan_id']]
    if (len(plan) != len(expected) or part not in plan
            or task.get('preview') != [m['content'] for m in expected]):
        return None
    for queued, original in zip(plan, expected):
        if (queued.get(KEY) != {'run_id': run.id} or queued.get('run_id') != run.id
                or any(queued.get(k) != v for k, v in original.items())
                or any(queued.get(k) for k in ('asset_key', 'attachments', 'contact_invitation'))):
            return None
    return {**(row.memory or {}), **{k: task['inputs'][k] for k in ('party_size', 'group_type')}}
