"""One optional conversational question per answered customer turn.

Independent clock/quota, same owner, channel window and quiet-hour boundaries.
Only successfully submitted replies arm it; no historical backfill.
"""
from datetime import datetime, timedelta, timezone

DELIVERED = {'simulated_delivered', 'submitted', 'sent', 'delivered', 'read'}


def stamp(value):
    result = datetime.fromisoformat(value.replace('Z', '+00:00'))
    return result if result.tzinfo else result.replace(tzinfo=timezone.utc)


def cancel(value):
    value.pop('interaction_pending', None)


def eligible(value, profile):
    return not (value.get('human_followup') or value.get('handoff') or value.get('opt_out')
        or value.get('lead_assist') or profile.get('reception_status') == 'abusive'
        or profile.get('contact_value') or profile.get('contact_status') in
        ('captured', 'provided', 'self_reported_added', 'attachment_pending_verification'))


def arm(value, profile, messages, now):
    policy = value.get('interaction_policy', {})
    round_id = value.get('interaction_round')
    if not policy.get('enabled') or not round_id or not eligible(value, profile):
        cancel(value)
        return
    if value.get('interaction_consumed_round') == round_id:
        return
    # A concrete customer appointment takes precedence. Vague consideration
    # is interpreted by the reception model and must not create an appointment.
    if value.get('interaction_appointment'):
        cancel(value)
        return
    incoming = [m for m in messages if m.get('direction') == 'incoming']
    if not incoming or incoming[-1].get('id') != round_id:
        cancel(value)
        return
    if any(m.get('status') == 'draft' for m in messages):
        return
    last = next((m for m in reversed(messages) if m.get('direction') == 'outgoing'), None)
    if not last or last.get('status') not in DELIVERED or last.get('interaction_touch'):
        return
    # The five-minute invitation or another successful touch restarts this
    # waiting interval, without granting another touch in the same round.
    value['interaction_pending'] = {'round_id':round_id,
        'due_at':(stamp(now) + timedelta(minutes=policy.get('minutes', 15))).isoformat(),
        'revision':policy.get('revision'), 'anchor_id':last.get('id')}


def due(value, now):
    pending = value.get('interaction_pending')
    if not pending or stamp(pending['due_at']) > stamp(now):
        return False
    other = value.get('next_check_at')
    # Existing task wins a collision, then successful delivery resets silence.
    return not other or stamp(pending['due_at']) < stamp(other)


def consume(value):
    pending = value.pop('interaction_pending', {})
    if pending:
        value['interaction_consumed_round'] = pending['round_id']


def task(context):
    if context.get('event') != 'interaction_due':
        return None
    return {'kind':'conversation_reengagement','instruction':
        '這是回答後沉默15分鐘的一次輕互動，不佔每日洗單額度。客戶沒有新發言。'
        '已問未答、已邀請聯絡或說考慮/討論/晚點聊，仍可選另一個容易回答、與旅遊需求相關的小問題；'
        '例如首次到西藏或同行出發地，但已知或問過的不要重問，不因語言推定身份。'
        '只用一條100字以內的簡短text問句，不重播介紹、不報價、不索取聯絡方式、不發圖片或引用話術。'
        '已有未答問題或說要討論，不是必須wait的原因；優先選一個不同的容易回答的小問題。'
        '明確拒聯、約定聯絡時間、醫療待評估或確實沒有合適新問題時wait。'
        '不改客戶資料、選線或下一次時間；本輪後沒有客戶新回覆就不再發15分鐘互動。'}


def delivery_allowed(part, value, profile, messages, policy, inbox_id):
    if not part.get('interaction_touch'):
        return True
    last = next((m for m in reversed(messages) if m.get('direction') == 'incoming'), {})
    return bool(policy.get('enabled') and inbox_id in policy.get('inbox_ids', [])
        and policy.get('revision') == part.get('interaction_revision')
        and part.get('interaction_round') == last.get('id') and eligible(value, profile))


def validation_error(decision, context):
    if not task(context):
        return None
    messages = decision.get('messages', [])
    if (decision.get('action') not in ('reply', 'wait') or len(messages)>1
            or decision.get('start_introduction') or decision.get('reference_introduction_route')
            or any(len(m.get('text', '')) > 100 or m.get('script_id') or m.get('quote_options') or m.get('asset_keys')
                   or m.get('purpose') == 'contact_invitation' for m in messages)):
        return '輕互動僅允許reply的一條100字以內text或wait；只留一個容易回答的新問題，不發介紹、報價、圖片或聯絡邀請。'
    return None
