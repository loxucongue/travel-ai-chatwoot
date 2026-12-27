"""Select short coaching examples from verified turn state, never from text triggers.

This module cannot select a product, alter a permission or schedule a message.
See docs/development/advisor-experience-20261223.md for sources and counterexamples.
"""
from app.reception_v3.ali_introduction import ROUTE as ALI


DISCOVERY = (
    '方向未定时，沿用已说的假期和兴趣，用有依据的体验差异启发选择，如多看一处还是少赶路。'
    '给一个合适方向及理由，不让客户先定目的地。没有适用产品时只谈规划和待核条件。'
)
CHOICE = (
    '需要比较时，先说哪条更合适，再用实际行程说明得到什么、舍掉什么、什么情况下另一条更好。'
    '假期紧看保留重点的短线。建议、可售、已选分别说。'
)
CONCERN = (
    '顾虑已知，用相关安排解释实际影响及可行替代。若同伴犹豫且原因未明，可轻问在意什么，'
    '不猜房型、价格或替人决定。要商量可给方便转述的一点依据，想自己看就留空间。'
)
HEALTH = (
    '谈到高反或吸氧，先接住本人感受。担心拍照或外观就回应这份顾虑，尊重每个人的防护选择。'
    '不附和嘲笑，不把没用氧当成值得追求的结果，不用过去的经历推断这次的适应、风险或恢复。'
    '适不适合出行或继续行程交由医生评估。问到配备才按实说明，不反复推介设备或用设备保证安全。'
)
FOLLOWUP = (
    '这次没有新回复。只在允许范围内补一条能解决上次顾虑或帮助决定的新信息。'
    '资料已给、问题已问又没有新帮助时用 wait。到期不意味着同意留资、换线或重启介绍。'
)
MARKET = (
    '按入口权限接待。中文可用熟悉的行程对照，英文用自然短句。家人要另一语种地图只核资料能否提供。'
    '同团分人看出发地、假期、年龄和证件，找大家能同行的时段，说明谁还缺哪项条件。'
    '外宾资格和导游语言另核，不凭聊天语言或住地推断。'
    '有价格顾虑，先用已核安排解释这位客人在意的体验差异。明确要调整或给了预算上限再比较取舍。'
    '同时问两地，围绕同一顾虑分别答。想连走才另核衔接与费用。'
)
PLANNING = (
    '若只是说打算何时去、时间还早，按季节介绍一条参考路线和一两个看点。'
    '不套用往季日历、费用或未开售话术，不承诺成行。'
)
INTEREST = (
    '若只是回答动机或偏好，沿新兴趣聊一项实际体验，不再回头问人数或列日期。'
)
ASKED = (
    '按 consultation.recent_exchanges 对照我方已问内容和客户接下来实际说了什么。'
    '本轮默认答完收住，省略可选尾问。对方只补了一部分，就用已知偏好给出可行的取舍。'
    '例如没说假期长短，可先建议精简和宽松两种走法，让客户自然补充。'
    '仅当客户主动要核价或核对具体安排、缺这一项就无法回答时，再简述原因澄清。'
)
QUESTION_PACE = '已连续提问，留意 consultation.question_pace。' + ASKED
ALI_INTEREST = (
    '想去阿里不等于想转山。尚在犹豫可先聊沿途湖泊、村落和徒步强度，明确要标准团照常答。'
    '部分或全员不转山按定制处理，先回应想怎么玩。分团、等候地、接送和费用都待核，不套标准报价。'
    '按最新客户原话核对全团人数及假期，两项齐全就按线路规则交接，否则只补问一项。'
    '不转山的子集人数和产品天数不能代填。'
)


def discussion_route(context):
    return ((context.get('route_understanding') or {}).get('selected_route')
            or context.get('inquiry_route')
            or (context.get('profile') or {}).get('discussion_route') or context.get('route_variant'))


def scenic_options(context):
    """Taiwan catalogue boundaries, not a choice or a customer attribute.

    The Sichuan entry conditions are from the 1.0 ali-1225 scenic policy.
    Expose them to the same adviser, without matching the customer's wording.
    """
    from app.reception_v3.contact_policy import fresh_questions
    from app.reception_v3.route_choice import ROUTE_DAYS
    from app.reception_v3.transport_sources import active_product

    skills = context.get('skills') or {}
    state = context.get('state') or {}
    if (skills.get('market') or state.get('handoff') or state.get('human_followup') or state.get('opt_out')
            or not fresh_questions(context)):
        return {}
    interpretation = context.get('route_understanding') or {}
    route = discussion_route(context)
    # Only the reviewed Ali edition supplies the trek and lake facts.
    supplement = (active_product(skills, ALI) or {}).get('ali_supplement')
    if route == ALI and supplement:
        return {'ali_without_kora': {
            'standard_route': ALI, 'standard_trek_days': 2, 'custom_quote_available': False,
            'custom_profile': '明确提出定制按阿里Skill记录 guest_segment，犹豫或只想了解不写 custom。',
            'custom_handoff_requires': ['party_size', 'trip_days'],
        }}
    travel = interpretation.get('travel_time') or {}
    topics = interpretation.get('answer_topics') or []
    if (route or skills.get('routing', {}).get('outside_catalog_action') != 'consult_advisor'
            or interpretation.get('intent') in ('select', 'decline', 'acknowledge', 'ambiguous')
            or topics and set(topics) <= {'contact', 'hotel', 'meals'}
            or travel.get('task') in ('check_actual_connections', 'explain_connections')
            or not any(k.startswith(('tibet_', 'peach_')) and active_product(skills, k)
                       for k in skills.get('routes', {}))):
        return {}
    entry = {
        'scope': '仅客户问从四川沿318全程进藏。仅问途经路段、转机或放弃此想法时不适用。所指不明先澄清。',
        'regular_shared_tour': False, 'custom_planning_min_people': 4,
        'use': '达到人数只可讨论包团，可行性及费用另核。只问有无先答，不据此选线、邀联或套其他线报价。',
    }
    days = travel.get('available_days') or (context.get('profile') or {}).get('trip_days')
    if supplement and not (type(days) in (int, float) and 0 < days < ROUTE_DAYS[ALI]):
        entry['comparison_only'] = {
            'route': ALI,
            'when': '仅愿意比较且重视沿途看景、假期容许时，可比较阿里环线的湖泊和村落。'
                    '这是另一条路线，标准团含两天转山。只想走318不展开。',
        }
    return {'sichuan_318_entry': entry}


def reply_focus(context, *, prior_topic, untagged_question, question_pace=None, recently_asked=False):
    """Carry a conditional prompt across tool calls, never infer a customer answer."""
    if context.get('event') != 'customer_message':
        return ''
    interpretation = context.get('route_understanding') or {}
    travel = interpretation.get('travel_time') or {}
    hints = []
    if (not interpretation.get('has_question') and not interpretation.get('answer_topics')
            and interpretation.get('intent', 'other') in ('other', 'inquire', 'acknowledge')
            and travel.get('task', 'none') == 'none' and not travel.get('quote_party_sizes')
            and not travel.get('available_days')
            and travel.get('date_scope', 'unspecified') in ('unspecified', 'departure_window')):
        if question_pace:
            hints.append(QUESTION_PACE)
        elif prior_topic == 'departure' or (untagged_question and travel.get('start')):
            hints.append(PLANNING)
        elif prior_topic == 'concern':
            hints.append(INTEREST)
        elif untagged_question:
            # Old human replies have no topic label. Let the main model choose
            # which (if either) applies, even with the optional interpreter off.
            hints.extend([PLANNING, INTEREST])
        if recently_asked and not question_pace:
            hints.append(ASKED)
    skills = context.get('skills') or {}
    if (not discussion_route(context) and not skills.get('market')
            and skills.get('routing', {}).get('outside_catalog_action') == 'consult_advisor'):
        hints.append('若问目录外定制，先用已知条件比较走法和取舍。区分想了解、希望按此询价和已选定。'
                     '未经本次核实的执行条件按 ownership.service_scope 说明，客户想要的不能说成已经安排。')
    if discussion_route(context) == ALI and ALI in skills.get('routes', {}) and not skills.get('market'):
        hints.append(ALI_INTEREST)
    if not hints:
        return ''
    return '本轮和前文待答问题优先，补齐条件后照常核对团期或费用。' + ''.join(hints)


def guidance(context, *, channels, acknowledged, focused=False):
    """Use existing permissions, discussion and delivery markers, without classifying the customer."""
    profile = context.get('profile') or {}
    skills = context.get('skills') or {}
    state = context.get('state') or {}
    event = context.get('event')
    if acknowledged:
        return '客户仅表示收到，简短承接，不复述费用、行程或刚问过的问题，不据此替客户选定方案。'

    if event == 'silence_due':
        parts = [FOLLOWUP]
        if profile.get('price_concern'):
            parts.append('预算顾虑尚在时，只补与这位客户有关且没讲过的实际差异，不转推其他产品。')
    else:
        route = discussion_route(context)
        if route in (state.get('completed_introductions') or []):
            parts = ['本线已介绍。沿客户最新问题补差异或遗漏，不重播整套图文。', CHOICE]
        elif route:
            parts = ['需介绍时先让客户看懂去哪、如何游览。车辆住宿按需解释，陌生体验先说实际安排。', CHOICE]
        else:
            parts = [DISCOVERY]
        parts.append(CONCERN)
        if not focused:
            parts.append('团期未出也能先谈适合的季节和走法，价格与能否成行须另核实。')

    if channels:
        parts.append('主动邀联限 invitation_channels。有具体协助价值才考虑一次，先答疑，没必要就停。')
    else:
        parts.append('不主动索取联系方式。客户主动指定渠道依配置承接，继续在这里答疑。')
    if skills.get('market'):
        parts.append(MARKET)
    return '\n'.join(parts)


def entry_guidance(context):
    """The low-cost unselected-route path has a smaller output contract."""
    if context.get('event') != 'silence_due':
        return ('问候只简短接住。首次可用轻松看景和多走几处这样的体验差异引出一个偏好，'
                '已说过的不再问。谢谢或收到只简短回应，不再次欢迎、追问或推荐。')
    if (context.get('profile') or {}).get('price_concern'):
        return '优先围绕顾虑说明有依据、没讲过的价值。没有合适依据或可用主题就等，不推无关目录。'
    return ('之前只问过去哪而对方未答，可主动给一次官网目录或一个好选择的体验差异。'
            '已知偏好就围绕它补一点具体帮助，目录不能取代针对性建议。没有新帮助就等。')
