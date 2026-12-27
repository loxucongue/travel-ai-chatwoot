"""Scope the verified Ali group introduction and its optional follow-ups."""

import re

from app.reception_v3.ali_knowledge import advice as advice, claim_error
from app.reception_v3.contact_policy import CAPTURED, DELIVERED, is_invitation
from app.reception_v3.message_chunks import split_parts
from app.reception_v3.message_references import message_route
from app.reception_v3.route_choice import rejects_current_route

ROUTE = 'tibet_ali_15d'
WRAP_UP = (
    '本輪是阿里普通拼團介紹收尾。優先回應實際需求。沒有待答事項，先用一個轉山亮點引出動機，'
    '動機已知就接喜好或尚未問過的月份、人數，只問一件事。asked 中已問過的不要再問。'
    '一般興趣或出行意向用month_wait，不啟動體能追問；沒有合適話題可以wait。'
)


def prepare(route):
    # Change the initial caption and its matching fact together. Leave group
    # assets, safety, schedule, quoted exclusions and operator overrides intact.
    route['guidance'] = route['guidance'].replace(
        '先問未知人數，再介紹及體能/月分。', '開場問過人數就不急著再問，介紹後依客人興趣引導。'
    ).replace(
        '6位（含）以上走獨立一團介紹後交接，4–5位不能自動當包團，明確要求包團才走訂製。',
        '人數達配置門檻時由顧問核對，只有客人明確要求包團才走獨團介紹。'
    )
    for item in route['facts']:
        if item['id'] == 'tibet_ali_15d.fitness':
            item['text'] = item['text'].replace(
                '詢問平時爬山或健走習慣', '深入諮詢難度、健康或報名準備時按需要了解平時爬山或健走習慣'
            )
    policy = route.get('followup_policy') or {}
    if 'month_wait' in policy.get('checkpoints', {}):
        policy['guidance'] = policy.get('guidance', '').replace(
            '體能問題依5分鐘', '普通興趣或規劃交流用month_wait。已詢問體能才依5分鐘'
        )
    key = 'tibet_ali_15d.trekkers'
    group = route['groups'].get('trekkers')
    fact = next((f for f in route['facts'] if f['id'] == key), None)
    if not group or not fact or group['text'] != fact['text']:
        return
    care, sep, optional = fact['text'].partition('需要背夫或馬匹')
    if (
        not sep
        or care != '導遊會照顧團員的行進狀況；每個人的體能不同，途中身體不適應及時告知。'
        or optional != '可由顧問協助了解，費用另計，也不能保證全段可騎馬。'
        or any(f.get('id') == 'tibet_ali_15d.optional_assistance' for f in route['facts'])
    ):
        return
    caption = (
        '我們採用兩天精華轉山，拼團最多6位，導遊會全程陪走，前後照應每位團員的步調。'
        '途中若覺得不舒服，請馬上告訴導遊，我們會依現場狀況協助急救，必要時協助安排就醫。'
    )
    group['text'] = fact['text'] = caption
    origin = fact.get('source_ref', '')
    fact['source_ref'] = '2026-12-20 業務確認：精華轉山與導遊陪走'
    route['facts'].append(
        {
            'id': 'tibet_ali_15d.optional_assistance',
            'text': '僅在詢問騎馬、背夫或相關費用時說明：' + sep + optional,
            'source_ref': origin,
        }
    )
    route['guidance'] += (
        '\n轉山介紹以兩天精華路段和導遊陪走為主，不保證兩天走完全程或一定安全。'
        '背夫、騎馬僅按需說明，正式報價保留另計項目。介紹後及沉默輕互動先聊興趣，深入諮詢才按需了解體能。'
    )


def wrap_up(context):
    """True only for an ordinary, unsolicited wrap-up of the Ali introduction."""
    route = ROUTE
    if (
        context.get('event') != 'introduction_completed'
        or context.get('route_variant') != route
        or context.get('buffered_questions')
    ):
        return False
    state, profile = context.get('state') or {}, context.get('profile') or {}
    product = (context.get('skills') or {}).get('routes', {}).get(route, {})
    if not product or (state.get('introduction_route') or route) != route:
        return False
    if any(
        state.get(k)
        for k in (
            'human_followup',
            'handoff',
            'opt_out',
            'lead_assist',
            'post_quote_pending',
            'handoff_after_plan',
            'appointment_pending',
            'route_checkpoint',
        )
    ):
        return False
    if (
        profile.get('group_type') == 'private'
        or profile.get('guest_segment') in ('custom', 'experienced')
        or profile.get('fitness_review') == 'needed'
        or profile.get('contact_value')
        or profile.get('contact_status') in CAPTURED
    ):
        return False
    size = profile.get('party_size') or profile.get('party_size_min')
    minimum = (product.get('large_party') or {}).get('minimum', 6)
    return not isinstance(size, int) or size < minimum


def selector(context):
    """Only the successfully delivered party selector for this route counts."""
    spec = context['skills']['routes'][ROUTE].get('intake') or {}
    if spec.get('field') != 'party_size' or not spec.get('question'):
        return None
    return next(
        (
            m['id']
            for m in reversed(context.get('messages', []))
            if m.get('direction') == 'outgoing'
            and m.get('status') in DELIVERED
            and not m.get('private')
            and m.get('id') and m.get('content')
            and m.get('route') in (None, '', ROUTE)
            and ((m.get('content_type') == 'input_select' and m['content'] == spec['question'])
                 or (m.get('v3_kind') == 'intake' and m.get('question_topic') == 'party'))
        ),
        None,
    )


def validation_error(decision, context):
    if error := claim_error(decision, context):
        return error
    # A nonessential wrap-up must not generate an early fitness timer.
    # Use the existing one-repair protocol. If repair fails the optional
    # wrap-up can be skipped, without retrying a real customer request.
    if not wrap_up(context) or decision.get('action') not in ('reply', 'wait'):
        return
    if any(
        decision.get(k)
        for k in ('handoff_reason', 'opt_out', 'stop_followup', 'notify_contact', 'start_introduction')
    ):
        return
    parts = decision.get('messages', [])
    if decision.get('followup_checkpoint') in ('quote_wait', 'contact_wait') or any(
        m.get('is_trip_quote') or m.get('purpose') == 'contact_invitation' for m in parts
    ):
        return
    if decision.get('followup_checkpoint', '').startswith('fitness_') or any(
        _SURVEY.search(m.get('text') or '') for m in parts
    ):
        return '普通拼團剛介紹完，接著聊興趣或出行意向，別做體能年齡調查。用month_wait；無合適話題可wait。'
    if selector(context) and any(
        m.get('question_topic') == 'party' or _PARTY_QUESTION.search(m.get('text') or '') for m in parts
    ):
        return '已成功送出同行人數選單，請換一個感興趣的話題，不要再問總人數。'


# These cover the original premature surveys, only on optional outbound turns.
_SURVEY = re.compile(
    r'(?:體能|体能|65\s*[歲岁]|幾歲|几岁|年齡|年龄)[^。！？?\n]{0,28}[?？嗎吗呢]'
    r'|(?:平時|平时|平常|有沒有|有没有|習慣|习惯).{0,8}(?:健走|爬山|運動|运动|登山)'
    r'|(?:健走|爬山|運動|运动|登山).{0,6}(?:習慣|习惯|經驗|经验)'
)
_PARTY_QUESTION = re.compile(
    r'(?:預計|预计|總共|总共|這次|这次|這趟|这趟|請問|请问|有)\s*(?:幾位|几位|幾人|几人|多少人)'
    r'(?:一起|同行|去|出發|出发|呢|嗎|吗|[？?])'
)


INTERACTION = (
    '先接一個轉山亮點，例如兩天精華路段或導遊全程陪走，再問客人期待的體驗。'
    '已知動機就順著喜好聊，不推斷信仰或記錄宗教身分。此時不列里程、海拔或詢問體能與年齡。'
)


def in_discussion(context):
    route = (context.get('profile') or {}).get('discussion_route') or context.get('route_variant')
    return route == ROUTE and route in context.get('skills', {}).get('routes', {})


def interaction_error(decision, context):
    if not in_discussion(context) or decision.get('action') != 'reply':
        return
    for part in decision.get('messages', []):
        text = part.get('text') or ''
        if _SURVEY.search(text) or re.search(r'[0-9０-９]\s*(?:公里|公尺|米|km)', text, re.I):
            return '現在是沉默後的輕互動，請接續轉山體驗，改問一個尚未聊過的興趣問題，無合適話題可wait。'


def _flow(row, value, run, decision, route, bundle):
    """A pause is a hint for a future customer turn, never an outbound job."""
    from app.reception_v3.large_party import policy_for
    from app.reception_v3.markets import has_copy, reply_locale
    if bundle.get('market') or run.input_snapshot.get('event') != 'customer_message':
        return
    current = row.controls.get('route_variant')
    if (route != ROUTE or route not in bundle['routes'] or current and current != route
            or not has_copy(bundle, reply_locale(bundle, row.memory))
            or route in value.get('completed_introductions', [])):
        value.pop('ali_intro_paused', None)
        return
    profile = row.memory or {}
    messages = decision['messages']
    dialogue = profile.get('_route_dialogue') or {}
    if dialogue.get('run_id') != run.id:
        dialogue = {}
    travel = dialogue.get('travel_time') or {}
    check = profile.get('_departure_check') or {}
    availability = ((check.get('result') or {}) if check.get('route') == route
                    and check.get('origin') != 'query' else {})
    partial = current == route and value.get('introduction_route') == route
    in_progress = partial and value.get('delivery_kind') == 'introduction'
    pending = current == route and (partial or value.get('intake_answered') or value.get('ali_intro_paused'))
    # The renderer can resolve an unqualified script ID to another product.
    # Apply the same catalog lookup before continuing a paused Ali introduction.
    if decision.get('route_choice') == 'recommend' or (pending and decision['action'] == 'reply'
            and any(message_route(bundle, m, route) != route for m in messages)):
        value.pop('ali_intro_paused', None)
        if pending and (in_progress or decision['start_introduction']):
            return 'other_route'
        return
    # A queued question belongs to the completion event of the active plan.
    # Declining contact exchange prevents a new pitch or resume, but cannot
    # cancel that event. Explicit stops, ownership and route guards still win.
    queued = (in_progress and decision['action'] == 'queue' and not decision['interrupt']
              and not decision['start_introduction'] and not decision.get('answer_before_introduction'))
    declined = profile.get('contact_capture_declined') or profile.get('contact_status') in ('declined', 'deferred')
    if (any(decision.get(k) for k in ('opt_out', 'notify_contact', 'stop_followup', 'await_customer',
                'reference_introduction_route'))
            or row.controls.get('human') or policy_for(bundle, route, profile)
            or any(value.get(k) for k in ('opt_out', 'handoff', 'lead_assist', 'await_customer',
                'group_advisor_pending', 'entry_comparison', 'human_followup', 'handoff_after_plan'))
            or rejects_current_route(route, profile) or profile.get('reception_status') == 'abusive'
            or profile.get('contact_value') or profile.get('contact_status') in CAPTURED
            or (declined and not queued)
            or profile.get('group_type') == 'private' or travel.get('group_type') == 'private'
            or profile.get('guest_segment') == 'custom' or profile.get('fitness_review') == 'needed'
            or availability.get('status') in ('unavailable', 'private_departure', 'shared_departure_request')
            or availability.get('reason_code') == 'business_confirmation_required'
            or profile.get('discussion_route') and profile['discussion_route'] != route
            or dialogue.get('intent') in ('decline', 'compare', 'ambiguous')
            or dialogue.get('selected_route') and dialogue['selected_route'] != route
            or any(m.get('route') and m['route'] != route or is_invitation(m)
                   or m.get('alternative_offer_route')
                   or not m.get('include_itinerary', True) for m in messages)):
        value.pop('ali_intro_paused', None)
        if pending and (in_progress or decision['start_introduction'] or decision.get('answer_before_introduction')):
            return 'suppress'
        return
    if decision['action'] != 'reply':
        return
    intake = {**bundle.get('intake', {}), **(bundle['routes'][route].get('intake') or {})}
    if (decision.get('route_choice') == 'selected' and not decision['start_introduction']
            and not decision['interrupt'] and decision.get('followup_checkpoint') in (None, '', 'month_wait')
            and not decision.get('next_check_minutes')
            and intake.get('enabled') and intake.get('field', 'party_size') == 'party_size'
            and not value.get('intake_status') and not value.get('delivery_kind')
            and not any(profile.get(k) for k in ('party_size', 'party_size_min', 'party_size_range'))
            and dialogue.get('intent') == 'select' and dialogue.get('selected_route') == route
            and not dialogue.get('has_question') and not dialogue.get('answer_topics')
            and len(messages) == 1 and messages[0].get('text') and messages[0].get('question_topic') == 'party'
            and not any(messages[0].get(k) for k in ('asset_keys', 'material_rule_id', 'quote_options', 'script_id', 'is_trip_quote'))
            and not any(m.get('direction') == 'outgoing' for m in row.messages)):
        return 'intake'
    # A direct response also takes ownership of a running presentation in V3.
    active = in_progress and (decision['interrupt'] or bool(messages))
    # Merged customer turns can consume intake_answered before a price answer.
    # With no live marker, only mark a pause. Never auto-send from stored messages.
    if (current == route and value.get('intake_status') == 'done' and not value.get('introduction_route')
            and not value.get('intake_answered') and not value.get('ali_intro_paused')
            and not value.get('delivery_kind') and not decision['start_introduction'] and messages):
        sent = [m for m in row.messages if m.get('direction') == 'outgoing'
                and not m.get('private') and m.get('status') in DELIVERED]
        if (sent and all(m.get('v3_kind') == 'intake' for m in sent)
                and any(m.get('overview_route') == route or m.get('asset_key') == 'ali15_map' for m in sent)):
            value['ali_intro_paused'] = True
        return
    if not pending:
        return
    # Checkpoints schedule future contact. They are not evidence of completion.
    # Do not replace a scheduled callback with an unsolicited continuation.
    if (decision.get('next_check_minutes') or decision.get('followup_checkpoint') not in
            (None, '', 'quote_wait', 'month_wait')):
        if active and messages and not decision.get('next_check_minutes'):
            value['ali_intro_paused'] = True
        if decision['start_introduction']:
            return 'suppress'
        return
    # A combined itinerary/price answer must be requested by the model. Neither
    # the presence of an itinerary map nor an old unanswered turn is permission.
    if (decision['start_introduction'] and (partial or value.get('ali_intro_paused'))
            or decision['interrupt'] and messages and decision.get('answer_before_introduction')
            and (active or value.get('intake_answered') or value.get('ali_intro_paused'))):
        return 'resume'
    if not decision['start_introduction'] and messages and (active or value.get('intake_answered')):
        value['ali_intro_paused'] = True


def prepare_turn(row, value, run, decision, selected_route, bundle):
    """Return an execution copy while retaining the model's original decision."""
    flow = _flow(row, value, run, decision, selected_route, bundle)
    if flow == 'resume':
        decision = {**decision, 'start_introduction': True, 'interrupt': True}
        run.trace = {**(run.trace or {}), 'ali_resume': True}
    elif flow in ('other_route', 'suppress'):
        decision = {**decision, 'start_introduction': False, 'interrupt': True,
                    'answer_before_introduction': False}
        if flow == 'suppress':
            answers = [] if row.controls.get('human') or value.get('handoff') else decision['messages']
            decision['messages'] = [{**m, 'include_itinerary': False} for m in answers]
            if decision.get('route_choice') == 'selected':
                decision['route_choice'] = 'unchanged'
            if decision.get('reference_introduction_route') == selected_route:
                decision['reference_introduction_route'] = ''
            run.trace = {**(run.trace or {}), 'ali_resume_suppressed': True}
    elif flow == 'intake':
        run.trace = {**(run.trace or {}), 'ali_intake': 'prepared_party_question'}
    return decision, flow


def mark_completed(value):
    value['completed_introductions'] = list(dict.fromkeys([*value.get('completed_introductions', []), ROUTE]))


def remaining(parts, messages, spec, decision, value):
    """Rebuild from active configuration. Only confirmed content and this answer count."""
    seen = [m for m in messages if m.get('direction') == 'outgoing' and not m.get('private') and m.get('status') in DELIVERED]
    covered = {m.get('asset_key') for m in seen if m.get('introduction_content')}
    overview_seen = any(m.get('overview_route') == ROUTE and m.get('content') for m in seen)
    texts = {m['content'].strip() for m in seen if m.get('content')}
    identity_fields = ('asset_key', 'media_id', 'media_hash')
    media = {(f, m[f]) for f in identity_fields for m in seen if m.get(f)}
    result = []
    for part in split_parts(parts):
        keys = {(f, part[f]) for f in identity_fields if part.get(f)}
        if media.intersection(keys):
            continue
        content = (part.get('content') or '').strip()
        group = part.get('ali_intro_group')
        if content and group:
            if content in texts or (group == 'itinerary_overview' and overview_seen):
                continue
            # Some captions changed between releases. On text-first groups a
            # confirmed introduction image also proves its prior caption ran.
            item = spec['groups'][group]
            if item.get('delivery_mode') == 'text_then_assets' and covered.intersection(item['assets']):
                continue
            if group in ('vehicle', 'accommodation') and any(
                    ('asset_key', k) in media for k in spec['groups'][group]['assets']):
                continue
        result.append(part)
        media.update(keys)
        if content:
            texts.add(content)
    quote_wait = decision.get('followup_checkpoint') == 'quote_wait'
    quotes = [p for p in result if p.get('post_quote_minutes')]
    if quote_wait and not quotes:
        quotes = [p for p in result if not p.get('introduction_content') and not p.get('overview_route')]
    if quotes:
        quotes[-1]['ali_quote_end'] = True
        result[-1]['ali_quoted_tail'] = True
    value.pop('ali_intro_paused', None)
    value['opening_started'] = True
    value.pop('opening_media_pending', None)
    if not result:
        mark_completed(value)
    return result


def quote_time(value, part, messages, now, later):
    """Anchor the follow-up to the last quote receipt, before trailing itinerary images."""
    if not part.get('ali_quoted_tail'):
        return now
    when = next((m['confirmed_at'] for m in reversed(messages)
                 if m.get('plan_id') == part.get('plan_id') and m.get('ali_quote_end')
                 and m.get('status') in DELIVERED and m.get('confirmed_at')), now)
    if value.get('route_checkpoint') == 'quote_wait' and value.get('appointment_pending'):
        value['next_check_at'] = later(when, value['next_check_minutes'] * 60)
    return when
