"""An explicit recommended presentation, without recording customer acceptance."""
from collections import Counter
import re

from app.reception_v3.message_chunks import split_parts

ACTION_INSTRUCTION = ('本轮若承诺现在提供完整线路介绍，必须同时生成start_introduction或'
    'reference_introduction_route对应的介绍动作；不能仅发送承诺文字。'
    '普通单项答疑不触发整套介绍；已介绍、客户拒绝或条件不适合时直接承接问题，不承诺重发。')


def interrupted_plan(messages, state):
    """Expose only the unfinished delivery scope, never cancelled draft text."""
    plan = state.get('delivery_plan_id')
    if not plan or state.get('handoff') or state.get('opt_out') or state.get('await_customer'):
        return None
    pending = [m for m in messages if m.get('plan_id') == plan and not m.get('proactive')
               and (m.get('status') == 'draft' or (m.get('status') == 'cancelled'
                    and m.get('cancel_reason') == 'customer_interrupted'))]
    reference = next((m.get('reference_introduction_route') or m.get('reference_comparison_route')
                      for m in pending if m.get('reference_introduction_route') or m.get('reference_comparison_route')), None)
    route = reference or (state.get('delivery_kind') == 'introduction' and state.get('introduction_route'))
    if not pending or not route:
        return None
    return {'route': route, 'kind': 'reference' if reference else 'introduction', 'remaining_parts': len(pending),
            'instruction': '旧计划被本轮消息打断。核对最新问题及适用条件。继续时先用messages答复，'
                '同线正式介绍用start_introduction=true，参考介绍沿用recommend和reference_introduction_route，'
                '系统只补未发图文。只答当前问题或不宜继续用interrupt=true，不承诺续发。'}


def remaining_parts(parts, delivered, previous_route):
    """Match the actual sent chunks, including a reference later chosen as the main route."""
    def route(part):
        if part.get('introduction_content'):
            return part.get('introduction_route') or previous_route
        return (part.get('reference_introduction_route') or part.get('reference_preface_route')
                or part.get('reference_comparison_route') or part.get('overview_route'))

    seen = Counter((route(m), m['content'].strip()) for m in delivered if m.get('content') and route(m))
    if not seen:
        return parts
    result = []
    for part in parts:
        target = route(part)
        if not target or not part.get('content'):
            result.append(part)
            continue
        for chunk in split_parts([part]):
            identity = (target, chunk['content'].strip())
            if seen[identity]:
                seen[identity] -= 1
            else:
                result.append(chunk)
    return result


# Bind the presentation to the delivery verb. A duration and an unrelated
# "arrangement" elsewhere in a sentence are not the object of that verb.
_PRESENTATION = (r'(?:(?:完整|(?:10|11|15|十|十一|十五)[日天])的?(?:安排|介紹|介绍|行程(?:安排|介紹|介绍)?)'
                 r'|[這这][條条]的安排)')
_SHOW = r'[給给為为幫帮][您你]先?(?:看|發|发|提供|介紹|介绍).{0,12}'
_DELIVERY = re.compile(
    rf'(?:{_SHOW}{_PRESENTATION}$'
    rf'|[給给][您你]看行程$|(?:{_PRESENTATION}|行程)(?:發|发|提供|介紹|介绍)[給给][您你])'
)
# A named itinerary may also caption a single map. Its actual asset binding
# remains subject to the usual product and delivery checks.
_NAMED_ITINERARY = re.compile(_SHOW + r'(?:\d{1,2}|十|十一|十五)[日天].{0,12}行程$')


def promised_introduction_without_action(decision):
    """Catch a present-tense full-presentation promise, not generic travel advice."""
    if decision.get('action') != 'reply' or decision.get('start_introduction') or decision.get('reference_introduction_route'):
        return False
    for message in decision.get('messages', []):
        text = message.get('text') or ''
        for sentence in re.split(r'[。！？!?\n；;]', text):
            if re.search(r'如果|若|之後|之后|稍後|稍后|可以|要不要|是否|已經|已经|上面|剛剛|刚刚', sentence):
                continue
            for clause in re.split(r'[，,：:～~]', sentence):
                clause = clause.strip()
                if _DELIVERY.search(clause) or not message.get('asset_keys') and _NAMED_ITINERARY.search(clause):
                    return True
    return False


INSTRUCTION = '''桃花介绍业务规则（2026-11-22）：客户想了解桃花，或同时想看9日与11日，尚未看过完整介绍且没有明确不上珠峰、只要9日、日期天数不适合等限制时，先给11日完整参考介绍，最后简短说明9日少珠峰段两天；不先追问要哪条或上不上珠峰。
这不是客户已选线：使用action=reply、route_choice=recommend、profile.discussion_route=peach_11d_2027、reference_introduction_route=peach_11d_2027、start_introduction=false，route_variant保留原值。系统发送配置完整图文并附上差异，messages仅放必要承接，不重复图文或差异，不添加另一选线问题。已选11日按原start_introduction流程；已介绍过、客户仅问单项或明确拒绝时不重新介绍。仅缺出发月份不阻止参考介绍，已有明确日期冲突须先处理。'''


INSTRUCTION += '\n桃花参考介绍时messages只简短说先提供11日行程，不另写或概括团期日期，准确团期由配置图文提供。'

SEASONAL_INSTRUCTION = '''季节不适合时的接待规则（2026-11-28）：
仅在正在讨论西藏相关行程时使用。客户桃花日期晚于产品最晚出发日，解释会错过这趟行程安排的赏花时段，2027桃花最晚4月10日出发，问一次是否愿意提前；不要只说不在范围/区间，也不要列出多个备选。4月10日不是所有地区桃花消失的日期；花况随天气变化，不保证观赏。
客户已明确不能改期，不再反复问改期。直接承接西藏全览10日作为一个参考方向，先load_skill查看资料。日期不匹配不阻止参考图文：例如4月15日全览未开放，说明该日无团，再介绍经典线路供改期参考。已明确停开的日期不说成有待确认，实际衔接可请顾问另核；不要只报限制后结束或立即转人工。询问原日期能否成行或报价才用get_departure_quote核对，不能把参考介绍说成原日期有团。可以自然邀请LINE/微信/WhatsApp传详细资料，已留资或拒绝联系不再索取。其他已知时长、珠峰偏好冲突先解释，不强推客户明确拒绝的安排。
蓝冰客户超出冬季产品开放时段，解释不是这条行程适合看冬季蓝冰的季节，不能承诺看到蓝冰；同样优先全览10日，不罗列备选，不把冰川本身说成不存在。不能把冬季蓝冰线路推荐给4月客户。
客户在常规西藏景点的上下文明确说这些都去过了，优先阿里15日作为深入游方向，不反复介绍原线路；北京等其他目的地去过不触发此规则。已说阿里也去过、不愿去或日期/时长/体能不适合时，不强推，保留阿里年龄体能核对要求。
适用且未介绍过的全览10日或阿里15日，可直接提供完整参考介绍：action=reply，route_choice=recommend，profile.discussion_route与reference_introduction_route填目标线路，route_variant保持原选线，start_introduction=false。必须先load_skill加载目标，不能把推荐记成客户选择。不适合或已经发过时不要生成重复介绍，先回答当前问题。'''
SEASONAL_INSTRUCTION += '''
业务明确允许为了吸引改期而介绍原日期不开放的线路。不要因为全览10日原日期无团就另推精华8日等日期匹配产品。不能改期、只想参考经典西藏的客人，直接生成全览10日reference_introduction_route；不要再问「想了解哪条」。参考介绍不能同时报价或声称原日期可出发。天数不足可以先简短介绍阿里价值，再问能否增加天数，不列云南/北京等备选清单。'''


def closed_window(route, check):
    """Only the matching product's checked window can constrain this action."""
    return bool(route and check and check.get('route') == route
                and (check.get('result') or {}).get('status') == 'unavailable')


def presentation_error(decision, route, check):
    if decision.get('start_introduction') and closed_window(route, check):
        return ('本次核对的时段该线路未开放，不能启动正式介绍。先说明核对结果，保留客户选择。'
                '若要展示其他日期的行程方向，使用适用的参考介绍或直接回答。')
    return None


def _card_reference_error(decision, context, target, continuing):
    """A new product card can request a presentation without changing the main route."""
    from app.reception_v3 import markets
    from app.reception_v3.contact_policy import is_invitation
    from app.reception_v3.context_routes import catalog_inquiry
    from app.reception_v3.party_quotes import structured_quote

    routes = context['skills']['routes']
    current = context.get('route_variant')
    topic = catalog_inquiry(context)
    state = context.get('state', {})
    locale = markets.reply_locale(context['skills'], context.get('profile'), decision.get('profile'))
    if ((current and current not in routes) or (not current and target == 'peach_9d_2027')
            or current == target or context['skills'].get('market')
            or (topic != target and not (continuing and not topic and state.get('delivery_plan_id')))
            or not markets.has_copy(context['skills'], locale)
            or decision.get('profile', {}).get('discussion_route') != target
            or not routes[target].get('introduction_sequence')):
        return '本轮没有可承接的对应线路卡片或未完成介绍。保留原选线，只答当前问题，不承诺发送完整行程。'
    if (any(state.get(k) for k in ('handoff', 'human_followup', 'opt_out', 'lead_assist'))
            or any(decision.get(k) for k in ('opt_out', 'notify_contact', 'await_customer', 'selection_evidence'))
            or any(is_invitation(m) or structured_quote(m) or m.get('budget') or m.get('route') not in (None, '', target)
                   for m in decision.get('messages', []))):
        return '当前权限或同轮动作与参考介绍冲突。保留客户限制，不选线、不邀联，只处理当前咨询。'
    return None


def validation_error(decision, context, *, from_card=False):
    latest = next((m.get('content','') for m in reversed(context.get('messages',[])) if m.get('direction')=='incoming'), '')
    if (decision.get('start_introduction') and decision.get('route_variant') == 'tibet_ali_15d'
            and context.get('route_variant') != 'tibet_ali_15d'
            and re.search(r'都去過|都去过|全去過|全去过', latest)
            and '阿里' not in latest):
        return '客户只说常规景点都去过，并未选择阿里。以recommend和reference_introduction_route提供阿里参考，保留原选线。'
    if promised_introduction_without_action(decision):
        return ACTION_INSTRUCTION + '尚未发送，请补齐对应动作；如不应介绍，请改为真实可执行的回复。'
    target = decision.get('reference_introduction_route')
    pending = context.get('interrupted_introduction')
    if pending and pending['kind'] == 'reference' and decision.get('action') == 'queue':
        return pending['instruction']
    if (pending and decision.get('action') == 'reply' and decision.get('messages') and not target
            and not any(decision.get(k) for k in ('start_introduction', 'interrupt', 'await_customer', 'opt_out', 'notify_contact'))):
        return pending['instruction']
    if not target:
        return None
    profile = {**context.get('profile', {}), **decision.get('profile', {})}
    if (context.get('event') != 'customer_message' or decision.get('action') != 'reply'
            or target not in context.get('skills', {}).get('routes', {})
            or decision.get('route_choice') != 'recommend' or profile.get('discussion_route') != target
            or decision.get('start_introduction')
            or (decision.get('route_variant') or '') != (context.get('route_variant') or '')):
        return '参考介绍只用于本轮客户咨询，保持原选线，以recommend讨论已启用目标线路；不能同时开始正式介绍。'
    from app.reception_v3.route_choice import ROUTE_DAYS, rejects_current_route
    days = profile.get('trip_days')
    required_days = ROUTE_DAYS[target]
    if rejects_current_route(target, profile) or isinstance(days, (int, float)) and days < required_days:
        return '客户已知偏好或天数不适合目标线路，不能强推参考介绍。'
    continuing = pending and pending['kind'] == 'reference' and pending['route'] == target
    if target == 'peach_9d_2027' or from_card:
        error = _card_reference_error(decision, context, target, continuing)
        if error:
            return error
    if any(m.get('status') in ('submitted', 'sent', 'delivered', 'read', 'simulated_delivered')
           and (m.get('reference_comparison_route') == target or not continuing and m.get('reference_introduction_route') == target)
           for m in context.get('messages', [])) or target in context.get('state', {}).get('completed_introductions', []):
        return '已有目标线路介绍记录，直接承接当前问题，不重复整套介绍。'
    return None
