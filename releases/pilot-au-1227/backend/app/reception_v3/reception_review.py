"""Read-only reporting over linked session, real receipts and actual handoff outcomes."""
from collections import defaultdict
import re

from sqlalchemy import select

from app.automation_api import safe_text
from app.automation_models import AutomationRun
from app.models import HandoffTask, MessageEvent, OutboundMessage, utcnow
from app.reception_v3 import service


LABELS = 'reception_feedback'
LABEL_NAMES = {'wrong_answer': '答复错误', 'price': '报价异常', 'missed': '漏答',
               'handoff': '交接异常', 'other': '其他反馈'}
CONFIRMED = {'delivered', 'read'}
SUBMITTED = CONFIRMED | {'sent', 'submitted'}
INVALID = {'failed', 'draft', 'cancelled', 'deleted', 'submission_unknown', 'submitting'}

# Chinese characters are word characters to Python. Boundaries based on \b or
# \w would miss a number, shared link or token directly adjacent to Chinese.
_SECRET = re.compile(
    r'(?i)(?:https?://|www\.)[^\s，。；、<>]+|sk-[a-z0-9_-]{12,}|bearer\s+[^\s，。；、]+')
_NUMBER = re.compile(r'(?<![0-9a-zA-Z_])[+＋]?\d(?:[ \t().（）\-]{0,4}\d){7,14}(?![0-9a-zA-Z_])')
_HANDLE = re.compile(
    r'(?i)((?:line|wechat|weixin|微信|whats\s?app|telegram)\s*'
    r'(?:(?:id|帳號|账号|號碼|号码)\s*[:：=是為为叫]?|[:：=是為为叫])\s*)[a-z0-9_.@+\-]+')


def masked(value):
    text = _SECRET.sub('[已脱敏]', str(value or ''))
    text = _NUMBER.sub(lambda m: m[0] if re.fullmatch(r'\d{4}-\d{2}-\d{2}', m[0]) else '[号码已脱敏]', text)
    return safe_text(_HANDLE.sub(r'\1[已脱敏]', text))


def route_label(key):
    """Display names for operators never grant access to a product or its prices."""
    if not key:
        return ''
    from app.route_packages import ROUTE_PACKAGES
    from app.reception_v3.markets import catalog
    if key in ROUTE_PACKAGES:
        return ROUTE_PACKAGES[key]['name']
    entry = catalog().get('products', {}).get(key, {})
    return (entry.get('zh-Hans') or [key])[0]


def _model(value):
    if not isinstance(value, str) or value.startswith('sk-') or not re.fullmatch(r'[A-Za-z0-9_.:/-]{1,96}', value):
        return ''
    return '' if '://' in value else value


def runs_for(db, ids, *, detail=False):
    """Never read an entire catalogue or return raw model requests, drafts or tool logs."""
    run = AutomationRun
    columns = [run.id, run.session_id, run.created_at, run.status, run.trace['release_id'].as_string(),
               run.trace['skill_digest'].as_string(), run.trace['model_http_calls'],
               run.trace['quote_review']['status'].as_string(), run.trace[LABELS],
               run.input_snapshot['skills']['market']['id'].as_string(),
               run.input_snapshot['route_variant'].as_string(), run.trace['failure_kind'].as_string(),
               run.input_snapshot['buffered_questions']]
    if detail:
        columns.extend([run.input_snapshot['skills']['digest'].as_string(),
                        run.input_snapshot['skills']['market']['release_version'].as_integer()])
    columns.append(run.trace['quote_review']['kind'].as_string().label('review_kind'))
    columns.append(run.trace['advisor_review']['status'].as_string().label('service_status'))
    query = select(*columns).where(run.session_id.in_(ids)).order_by(run.session_id, run.id)
    previous = {}
    result = defaultdict(list)
    for record in db.execute(query):
        run_id, session_id, at, status, release, digest, calls, quote, labels, market, route, failure = record[:12]
        calls = [c for c in (calls or []) if isinstance(c, dict)]
        models = [model for c in calls if (model := _model(c.get('model')))]
        changed = bool(any(c.get('fallback_reason') for c in calls)
                       or len(set(models)) > 1 or models and previous.get(session_id, models[0]) != models[0])
        if models:
            previous[session_id] = models[-1]
        flags = []
        if changed:
            flags.append('模型切换')
        if failure == 'transport' or any(c.get('status') == 'failed' for c in calls):
            flags.append('模型调用失败')
        if status == 'failed':
            flags.append('运行失败')
        if quote and quote not in ('closed', 'resolved'):
            flags.append('服务待核' if record.review_kind == 'advisor' else '报价待核')
        if record.service_status in ('pending', 'claimed'):
            flags.append('服务待核')
        flags.extend(LABEL_NAMES[label['kind']] for label in labels or [] if label['status'] != 'rejected')
        incoming = [m for m in record[12] or [] if not m.get('private') and m.get('direction', 'incoming') == 'incoming']
        questions = [masked(m.get('content') or '客户发送附件') for m in incoming] if detail else []
        # Old reviews may predate the latest masking rules. Keep stored history
        # intact and sanitize both customer-facing and internal free text on read.
        shown_labels = [{**label, **{k: masked(label[k]) for k in ('note', 'review_note') if k in label}}
                        for label in labels or []] if detail else []
        result[session_id].append(dict(run_id=run_id, at=at, release_id=release or '',
            market_version=record[14] if detail else None,
            digest=digest or (record[13] if detail else '') or '', model=' → '.join(dict.fromkeys(models)),
            status=status, issue='、'.join(dict.fromkeys(flags)), questions=questions, answers=[],
            _question_ids=[m.get('id') for m in incoming],
            labels=shown_labels, market=market or '', route=route or ''))
    return result


def live_facts(db, ids, *, detail=False):
    """Provider records can advance after the session's submitted snapshot."""
    events, receipts, tasks = defaultdict(dict), defaultdict(dict), defaultdict(list)
    if ids:
        ev = MessageEvent
        columns = [ev.conversation_state_id, ev.chatwoot_message_id, ev.direction, ev.status, ev.attribution,
                   ev.created_at, ev.private]
        if detail:
            columns.append(ev.content)
        for data in db.execute(select(*columns).where(ev.conversation_state_id.in_(ids))):
            cid, mid, direction, status, attribution, created_at, private = data[:7]
            events[cid][mid] = dict(id=f'cw-{mid}', direction=direction, status=status,
                                    attribution=attribution, created_at=created_at, private=private,
                                    content=data[7] if detail else '')
        out = OutboundMessage
        for cid, mid, status in db.execute(select(out.conversation_state_id, out.chatwoot_message_id, out.status)
                .where(out.conversation_state_id.in_(ids), out.chatwoot_message_id.is_not(None))):
            receipts[cid][mid] = status
        for task in db.scalars(select(HandoffTask).where(HandoffTask.conversation_state_id.in_(ids))):
            tasks[task.conversation_state_id].append(task)
    return events, receipts, tasks


def _channel_id(message):
    if message.get('chatwoot_message_id'):
        return message['chatwoot_message_id']
    key = message.get('id') or ''
    return int(key[3:]) if isinstance(key, str) and key.startswith('cw-') and key[3:].isdigit() else None


def masked_questions(db, row, buffered):
    """A later privacy correction takes precedence over the original model input."""
    public = [m for m in buffered or [] if not m.get('private') and m.get('direction', 'incoming') == 'incoming']
    ids = {_channel_id(m) for m in public} - {None}
    if row.environment == 'live' and getattr(row, 'engine_version', None) == 'pilot3':
        from app import pilot
        hidden = pilot.withdrawn_inputs(db, row)
        public = [m for m in public if m.get('id') not in hidden and f"cw-{_channel_id(m)}" not in hidden]
        # A pilot reference points to a channel message, never to an old
        # unredacted snapshot. Removed, private or reassigned sources vanish.
        events = dict(db.execute(select(MessageEvent.chatwoot_message_id, MessageEvent.content).where(
            MessageEvent.conversation_state_id == row.conversation_state_id,
            MessageEvent.chatwoot_message_id.in_(ids), MessageEvent.direction == 'incoming',
            MessageEvent.private.is_(False),
            MessageEvent.status.is_distinct_from('deleted'))).all())
        return [masked(events[mid] or '客户发送附件') for m in public if (mid := _channel_id(m)) in events]
    private = set()
    if row.environment == 'live' and ids:
        private.update(db.scalars(select(MessageEvent.chatwoot_message_id).where(
            MessageEvent.conversation_state_id == row.conversation_state_id,
            MessageEvent.chatwoot_message_id.in_(ids), MessageEvent.private.is_(True))))
    return [masked(m.get('content') or '客户发送附件') for m in public if _channel_id(m) not in private]


def _transcript(row, events, receipts):
    if row.environment != 'live':
        return [m for m in row.messages if not m.get('private')]
    # Merge by channel id, not by the text of identical customer questions.
    transcript = {mid: dict(event) for mid, event in events.items() if not event.get('private')}
    for message in row.messages:
        mid = _channel_id(message)
        if not mid:
            continue
        event = events.get(mid, {})
        if event.get('private') or message.get('private'):
            transcript.pop(mid, None)
            continue
        transcript[mid] = {**message, **event}
    # Provider events may arrive before a local session copy or be written by a
    # human. Apply the same receipt precedence even if there is no session copy.
    for mid, item in transcript.items():
        if item.get('direction') == 'outgoing':
            event = events.get(mid, {})
            statuses = {receipts.get(mid), event.get('status')}
            if 'failed' in statuses:
                item['status'] = 'failed'
            elif statuses & CONFIRMED:
                item['status'] = 'delivered'
            else:
                # A session-only copy cannot prove delivery by the provider.
                saved = item.get('status')
                item['status'] = receipts.get(mid) or event.get('status') or ('submitted' if saved in CONFIRMED else saved)
    return [m for _, m in sorted(transcript.items())]


def session_item(row, inbox, team, runs, live):
    cid = row.conversation_state_id
    events, receipts, tasks = (part.get(cid, {}) for part in live)
    messages = _transcript(row, events, receipts)
    inbound, replied, confirmed = {}, set(), set()
    answer_map = {run['run_id']: run for run in runs}
    private_ids = {m['id'] for m in events.values() if m.get('private')}
    targets_by_run = {}
    for key, run in answer_map.items():
        ids = run.pop('_question_ids', [])
        targets_by_run[key] = {mid for mid in ids if mid}
        if private_ids and ids and run['questions']:
            run['questions'] = [text for mid, text in zip(ids, run['questions']) if mid not in private_ids]
    legacy_targets = {}
    waiting = {q['id'] for q in service.pending_questions(row)}
    human = bool(row.controls.get('human'))
    flags = []
    for message in messages:
        direction, status = message.get('direction'), message.get('status')
        if direction == 'outgoing' and status == 'failed':
            flags.append('发送失败')
        if status in INVALID:
            continue
        if direction == 'incoming' and message.get('id'):
            inbound[message['id']] = message.get('created_at')
            continue
        if direction != 'outgoing':
            continue
        simulated = row.environment == 'playground'
        if status not in ({'simulated_delivered'} if simulated else SUBMITTED):
            continue
        run = answer_map.get(message.get('run_id'))
        if run and message.get('content'):
            run['answers'].append(masked(message['content']))
        advisor = message.get('attribution') in ('human', 'inferred_human')
        if advisor:
            human = True
        if (message.get('proactive') or message.get('quote_pending') or message.get('advisor_check_notice')
                or message.get('v3_kind') in ('opening', 'price_notice')):
            continue
        # Scope replies to the questions that this run saw. Later receipt-bearing
        # parts may confirm the same target, so de-duplicate each metric separately.
        if 'answered_ids' in message:
            targets = set(message['answered_ids'] or [])
        elif targets_by_run.get(message.get('run_id')):
            targets = targets_by_run[message['run_id']]
        else:
            # Historical snapshots sometimes lack ids. Only one outstanding
            # question is unambiguous, and all chunks of the same reply must
            # keep that original association if a new message arrives mid-send.
            key = (message.get('run_id'), message.get('plan_id'))
            candidates = inbound.keys() - replied
            targets = candidates if len(candidates) == 1 and (simulated or run or advisor) else set()
            if any(key):
                targets = legacy_targets.setdefault(key, targets)
            if not targets and candidates:
                flags.append('回复关联待核')
        targets = (targets & inbound.keys()) - waiting
        replied.update(targets)
        if not simulated and status in CONFIRMED:
            confirmed.update(targets)
    unanswered = inbound.keys() - replied
    dates = [service.date(inbound[mid]) for mid in unanswered if inbound[mid]]
    now = service.date(row.virtual_now if row.environment == 'playground' else utcnow())
    seconds = max(0, int((now - min(dates)).total_seconds())) if dates else 0
    if unanswered:
        flags.append('未答')
    for run in runs:
        if run['issue']:
            flags.extend(run['issue'].split('、'))
    handed = human or any(t.claimed_at or t.status == 'claimed' for t in tasks)
    closed = bool(tasks and all(t.status == 'completed' and t.completed_at and t.completed_by for t in tasks))
    if any(t.status == 'pending' for t in tasks):
        flags.append('待接手')
    latest = runs[-1] if runs else {}
    market = latest.get('market') or row.controls.get('market_preview')
    product = row.controls.get('route_variant') or latest.get('route') or ''
    return dict(session_id=row.id, environment=row.environment, inbox_binding_id=row.inbox_binding_id,
                inbox_name=inbox or '', route_name=route_label(product),
                team=team or inbox or '个人演练', market=market or ('unknown' if '_market_release' in row.controls else 'tw'),
                route=product,
                last_at=next((m['created_at'] for m in reversed(messages) if m.get('created_at')),
                             latest.get('at') or row.created_at),
                inbound=len(inbound), replied=len(replied), unanswered=len(unanswered), wait_seconds=seconds,
                delivered=len(confirmed), simulated=len(replied) if row.environment == 'playground' else 0,
                handoff=bool(handed), closed=closed, issues=list(dict.fromkeys(flags)),
                failed_runs=sum(r['status'] == 'failed' for r in runs),
                model_switches=sum('模型切换' in r['issue'] for r in runs), latest_run_id=latest.get('run_id'))


def summary(items):
    totals = {k: sum(i[k] for i in items) for k in (
        'inbound', 'replied', 'delivered', 'simulated', 'unanswered', 'failed_runs', 'model_switches')}
    return dict(totals, sessions=len(items), handoffs=sum(i['handoff'] for i in items),
                closed=sum(i['closed'] for i in items), issues=sum(bool(i['issues']) for i in items),
                oldest_wait_seconds=max((i['wait_seconds'] for i in items), default=0))
