"""Evidence-backed next-day contact priority within the existing follow-up task.

The reception model interprets questions/refusals; the executor owns dates,
delivery history and ordering. No separate model call or timer is introduced.
"""
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field
from typing import Literal

from app.reception_v3.seasonal_quotes import contains_trip_quote

from app.reception_v3.contact_policy import (
    DELIVERED, can_offer, is_invitation, proactive_channels, requested_channel, third_party_invitation,
)


class LeadReview(BaseModel):
    model_config = ConfigDict(extra='forbid')
    question_message_ids: list[str] = Field(default_factory=list, max_length=100)
    contact_status: Literal['unknown', 'invited', 'provided', 'declined', 'deferred'] = 'unknown'
    contact_message_id: str = ''


def local_day(value, zone='Asia/Taipei'):
    stamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.astimezone(ZoneInfo(zone)).date()


def task(context):
    from app.reception_v3.alternative_followup import task as alternative_task
    if alternative_task(context):
        return None
    from app.reception_v3.route_followup import policy_for
    from app.reception_v3.post_quote import due, eligible
    post_quote = due(context)
    policy = policy_for(context.get('skills',{}),context.get('route_variant',''),context.get('profile',{}))
    if policy and policy.get('lead_priority_override') and not post_quote:
        return None
    config = context.get('skills', {}).get('lead_capture', {})
    state = context.get('state', {})
    if (context.get('event') != 'silence_due' or not config.get('enabled')
            or not (config.get('post_quote_invitation_minutes') if post_quote else config.get('next_day_invitation_enabled'))
            or not can_offer(context)):
        return None
    if config.get('require_supported_route', True) and context.get('route_variant') not in context['skills'].get('routes', {}):
        return None
    if post_quote and not eligible(state, context.get('profile', {}), context.get('messages', [])):
        return None
    history = [m for m in context.get('messages', []) if not m.get('private') and (m.get('direction') == 'incoming'
               or m.get('direction') == 'outgoing' and m.get('status') in DELIVERED)]
    incoming = [m for m in history if m.get('direction') == 'incoming' and m.get('created_at')]
    if not incoming:
        return None
    quotes = [m for m in history if m.get('direction') == 'outgoing' and
              (m.get('id') in state.get('post_quote_pending', {}).get('quote_ids', []) if post_quote
               else m.get('post_quote_minutes') or contains_trip_quote(m.get('content', '')))]
    if post_quote and not quotes:
        return None
    zone = (context['skills'].get('silence') or {}).get('timezone') or 'Asia/Taipei'
    channels = '／'.join(proactive_channels(config, context.get('profile')))
    if not channels:
        return None
    rule = '已实际报价或有效咨询达到阈值时，次日首次触达先邀请私讯；同一轮不发洗单素材。'
    if post_quote:
        rule = ('本轮为实际报价后到期的一次私讯审核。审核全部历史（包括人工消息），已邀请、已留资、拒绝或约定稍后时只wait，不发送其他跟进。'
                + ('只有能为客户提供具体帮助时才发一条邀请，否则wait。' if context['skills'].get('market') else '否则只发一条邀请。'))
    # A reply delivered after midnight does not become a next-day invitation
    # just because the customer's question arrived the preceding evening.
    anchor = max(local_day(m['created_at'], zone) for m in incoming + quotes if m.get('created_at'))
    return {'next_day': local_day(context['now'], zone) > anchor, 'post_quote_due': post_quote,
            'question_threshold': config.get('consultation_turn_threshold', 3),
            'quoted_message_ids': [m['id'] for m in quotes if m.get('id')],
            'evidence_messages': [{k: m[k] for k in ('id', 'direction', 'content', 'created_at') if k in m}
                                  for m in history],
            'instruction': rule + f'主动邀请只可使用这些渠道：{channels}。审核有效咨询与既有留资意愿，返回lead_review，引用真实消息ID。'}


def outcome(decision, context):
    """Return ordinary/wait/invite, rejecting invented or repeated evidence."""
    review_task = task(context)
    if not review_task:
        from app.reception_v3.post_quote import due
        return 'wait' if due(context) else 'ordinary'
    if decision.get('opt_out') is True:
        return 'wait'
    if decision.get('action') == 'handoff':
        return 'ordinary'
    if review_task['post_quote_due'] and context['skills'].get('market') and decision.get('action') == 'wait':
        return 'wait'
    raw = decision.get('lead_review')
    if raw is None:
        raise ValueError('本轮需lead_review，先审核历史咨询与联系方式，再决定跟进。')
    review = LeadReview.model_validate(raw)
    evidence = {m['id']: m for m in review_task['evidence_messages'] if m.get('id')}
    ids = review.question_message_ids
    if len(ids) != len(set(ids)) or any(
            key not in evidence or evidence[key]['direction'] != 'incoming'
            or not evidence[key].get('content', '').strip() for key in ids):
        raise ValueError('咨询证据必须为不同的真实客户文字消息ID，不能引用机器人回复、空附件或重复计数。')
    if review.contact_status != 'unknown':
        source = evidence.get(review.contact_message_id)
        direction = 'outgoing' if review.contact_status == 'invited' else 'incoming'
        if not source or source['direction'] != direction:
            raise ValueError('既有邀请、留资、拒绝或预约稍后联系必须引用对应真实消息ID。')
        return 'wait' if review_task.get('post_quote_due') else 'ordinary'
    qualified = bool(review_task['quoted_message_ids']) or len(ids) >= review_task['question_threshold']
    return ('invite' if review_task['next_day'] or review_task.get('post_quote_due') else 'wait') if qualified else 'ordinary'


def defer_until_next_day(value, context, decision, now):
    """Move an existing finite slot to the next opening. Never queue a send."""
    from copy import deepcopy
    from app.reception_v3.service import date, later, schedule_daily_followup

    skills = context.get('skills', {})
    silence = skills.get('silence', {})
    intervals = silence.get('intervals_minutes') or []
    step = value.get('silence_step', 0)
    if (context.get('event') != 'silence_due' or decision.get('action') != 'wait'
            or decision.get('stop_followup') or decision.get('lead_review') is None
            or not silence.get('enabled') or silence.get('daily_at')
            or silence.get('initial_checkpoints_minutes') is not None or step >= len(intervals)
            or any(value.get(k) for k in ('appointment_pending', 'post_quote_pending',
                                          'alternative_pending', 'route_checkpoint'))
            or not skills.get('lead_capture', {}).get('next_day_invitation_enabled')):
        return False
    current = {**context, 'state': value, 'now': now}
    if not can_offer(current, decision) or outcome(decision, current) != 'wait':
        return False
    # An eligible same-day wait is not a used invitation. No new customer
    # evidence was created, so the seven-day horizon cannot move forward.
    incoming = [m['created_at'] for m in current['messages'] if m.get('direction') == 'incoming'
                and not m.get('private') and m.get('created_at')]
    value.update(followup_last_customer_at=max(incoming, key=date), followup_settings=deepcopy(silence),
                 next_check_minutes=None, last_reason=decision.get('reason', ''))
    prior_limit = value.get('followup_until')
    schedule_daily_followup(value, {**silence, 'daily_at': silence.get('active_start') or '09:00'}, now, reset=True)
    if prior_limit and date(prior_limit) < date(value['followup_until']):
        value['followup_until'] = prior_limit
        if value.get('next_check_at') and date(value['next_check_at']) >= date(prior_limit):
            value.update(next_check_at=None, followup_skip_reason='outside_channel_window')
    if value.get('next_check_at'):
        # Existing finite schedules calculate every later slot from this anchor.
        value['followup_anchor'] = later(value['next_check_at'], -sum(intervals[:step + 1]) * 60)
    return True


def invitation_error(decision, context):
    invitations = [m for m in decision.get('messages', []) if is_invitation(m)]
    if len(invitations) > 1:
        return '本轮联系邀请只可有一条。'
    if invitations:
        if not context.get('skills', {}).get('market') and third_party_invitation(invitations[0]):
            return '联系邀请只面向当前对话人。代询时继续与本人沟通，保留客户问题的答复。'
        preference = requested_channel(context, decision)
        if not preference and not can_offer(context, decision):
            return '当前不允许再次主动邀联。只处理当前问题，仍可承接客户自愿提供的联系方式。'
        if context.get('event') == 'silence_due' and (
                (decision.get('lead_review') or {}).get('contact_status', 'unknown') != 'unknown'):
            return '历史已邀请、已留资、拒绝留资或约定稍后联系，本次沉默节点不能重复邀请。'
        script = invitations[0].get('script_id')
        if script in ('contact_email', 'contact_email_alternative'):
            config = context.get('skills', {}).get('lead_capture', {})
            if 'Email' not in config.get('channels', []) or (
                    'Email' not in proactive_channels(config) and preference != 'Email'
                    and context.get('profile', {}).get('contact_preference') != 'Email'):
                return 'Email 仅在客户主动指定且当前入口支持时使用。'
    return None


def validation_error(decision, context):
    error = invitation_error(decision, context)
    if error:
        return error
    try:
        result = outcome(decision, context)
    except ValueError as exc:
        return str(exc)
    if result == 'wait' and (decision['action'] != 'wait' or decision['messages'] or decision['start_introduction']):
        return '本轮私讯审核要求wait，不发送邀请或洗单（尚未到期，或历史已有邀请/留资/拒绝/延期）。'
    if result == 'invite':
        messages = decision['messages']
        if (decision['action'] != 'reply' or decision['start_introduction'] or len(messages) != 1
                or not is_invitation(messages[0])
                or not (messages[0].get('text') or messages[0].get('script_id'))
                or messages[0].get('asset_keys') or messages[0].get('material_rule_id')):
            return '本轮仅发送一条自然的私讯邀请（purpose=contact_invitation），不附洗单图文或再介绍。'
    return None
