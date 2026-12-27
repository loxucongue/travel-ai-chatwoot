"""Reference the approved entity independently of acknowledgement-before-handoff."""
from typing import Literal
from unicodedata import normalize

from pydantic import BaseModel

from app.reception_v3.contact_policy import fresh_questions

COMPANY_NAME = '國旅環球(北京)國際旅行社有限公司上海分公司'
IDENTITY_TEXT = f'我們是{COMPANY_NAME}'
OFFICE_TEXT = f'您好，{IDENTITY_TEXT}，在台灣有代理喔'
LICENSE_TEXT = 'China2Go屬於CITS中國國旅(1954年成立)的入境服務體系，主要接待台灣、港澳、東南亞及海外旅客。台灣這邊目前是透過線上顧問做行程諮詢與規劃'
ACCEPTED = {'submitted', 'sent', 'delivered', 'read', 'simulated_delivered'}
CompanyInquiry = Literal['', 'identity', 'office', 'license', 'both']
DESCRIPTION = '本轮普通名称、分公司归属用 identity 随正常答复提供。仅明确问台湾代理或据点、公司登记或执照时采用相应的答后交接动作。'
INSTRUCTION = f"""公司咨询只看客户本轮问我方的事项。客户本人要求真人或不再回复时优先尊重，省略 company_inquiry。
问哪家公司、哪家旅行社、哪一省市的分公司，选 company_inquiry="identity"、action="reply"。
系统先给已审核主体「{COMPANY_NAME}」。messages 直接承接同轮其他需求，照常答目的地、报价等；只问名称可留空数组。外语保留原名，其他答复按客户语言。
简称、品牌关系或地点不能证明两个主体相同或不同。问是否同一家时仍给 identity，主体比对待核（有 service_reply 时选 entity）。
对方自述同业可继续介绍已发布产品。具体合作条件须另核，有 service_reply 且确实问到合作时选 partnership。
仅明确问我方台湾代理或合作旅行社、台湾办公室或实体据点、在台湾当面咨询，选 "taiwan_office_or_agent"；
明确问我方营业执照、公司行号、登记资料或合法经营证明，选 "license_or_registration"；两项都问选 "both"。
这三类即使同问其他事项也用 action="wait"、messages=[]、start_introduction=false。系统先发审核说明，提交成功后顾问接续核实其余问题。
所在地、文字和名片不能证明据点、人员身份或账号真伪。问到接待身份如实说明是 AI 旅游助手。地址、代理与证照只用审核说明。其他情况省略该字段。
"""


class _CompanyAction(BaseModel):
    # The model must distinguish a request for local representation from a
    # question about the name. Keep stored delivery kinds and pending plans stable.
    company_inquiry: Literal['', 'identity', 'taiwan_office_or_agent', 'license_or_registration', 'both'] = ''


def action_schema():
    return _CompanyAction.model_json_schema()['properties']['company_inquiry']


def normalize_action(context, raw):
    """Scope ambiguous short actions to a single input, never a batch of questions."""
    kind = raw.get('company_inquiry')
    if not kind:
        return raw
    if kind in ('office', 'license'):
        # One historical single-message decision has only one possible source.
        # A merged turn needs the explicit action, using the same repair path
        # as any other invalid field. A requested takeover never waits for this.
        requested = raw.get('action') == 'handoff' and raw.get('handoff_type') == 'requested'
        if not requested and not raw.get('opt_out') and len(fresh_questions(context)) > 1:
            _CompanyAction.model_validate(raw)
        return raw
    if kind in ('taiwan_office_or_agent', 'license_or_registration'):
        return dict(raw, company_inquiry='office' if kind == 'taiwan_office_or_agent' else 'license')
    return raw


def resolve_identity(context, decision):
    """Expand one approved reference into an ordinary, fully validated reply."""
    if decision.get('company_inquiry') != 'identity' or context.get('skills', {}).get('market'):
        return decision
    state = context.get('state', {})
    if (decision.get('action') != 'reply' or decision.get('opt_out') or state.get('opt_out')
            or state.get('handoff') or state.get('company_handoff_pending') or not fresh_questions(context)):
        return decision
    from app.reception_v3.markets import reply_locale
    from app.reception_v3.runtime import Message

    locale = reply_locale(context.get('skills', {}), context.get('profile'), decision.get('profile'))
    text = IDENTITY_TEXT if locale == 'zh-Hant' else COMPANY_NAME
    messages = decision['messages']
    # An exact public name already included in an answer needs no second
    # copy. This only deduplicates our reference, never edits the answer.
    if not any(COMPANY_NAME in normalize('NFKC', m.get('text') or '') for m in messages):
        messages = [Message(text=text).model_dump(), *messages]
    # Consume exactly once, before pricing, contact and delivery checks. The
    # original reply, its product references and customer facts stay intact.
    result = dict(decision, company_inquiry='', messages=messages)
    if result.get('substantive_reply') is None:
        result['substantive_reply'] = True
    return result


def requested_kind(context, decision):
    """Only the current customer turn can authorize a company disclosure."""
    kind = decision.get('company_inquiry')
    if (kind in ('office', 'license', 'both') and fresh_questions(context)
            and not (decision.get('action') == 'handoff' and decision.get('handoff_type') == 'requested')):
        return kind


def begin(row, run, kind):
    if kind not in ('office', 'license', 'both'):
        return False
    from app.reception_v3 import service
    value = service.state(row)
    if value.get('handoff') or value.get('opt_out') or row.controls.get('human'):
        return False
    if value.get('company_handoff_pending'):
        return True
    row.messages = [{**m, 'status': 'cancelled'} if m.get('status') == 'draft' else m for m in row.messages]
    for key in ('post_quote_pending', 'alternative_pending', 'handoff_after_plan'):
        value.pop(key, None)
    value.update(pending_event=None, next_check_at=None, next_check_minutes=None,
                 answering_questions=list(value.get('buffered_questions', [])),
                 intake_deadline=None, intake_status='done', buffered_questions=[],
                 route_review_pending=False, departure_review_pending=False)
    text = OFFICE_TEXT if kind == 'office' else LICENSE_TEXT if kind == 'license' else OFFICE_TEXT + '\n\n' + LICENSE_TEXT
    service.append_plan(row, value, [{'content': text, 'content_type': 'text'}], 'company_inquiry', 0, run.id)
    value['company_handoff_pending'] = {'plan_id': value['delivery_plan_id'], 'kind': kind}
    service.save(row, value)
    row.due_at = None
    run.trace = {**(run.trace or {}), 'execution_reason': 'company_answer_then_handoff', 'company_inquiry': kind}
    return True


def finish(db, row):
    from app.reception_v3 import service
    value = service.state(row)
    pending = value.get('company_handoff_pending')
    if not pending or value.get('handoff') or value.get('opt_out') or row.controls.get('human'):
        return False
    parts = [m for m in row.messages if m.get('plan_id') == pending['plan_id']]
    if not parts or any(m.get('status') not in ACCEPTED for m in parts):
        return False
    value.pop('company_handoff_pending', None)
    reason = {'office': '客户询问台湾办公室或代理', 'license': '客户询问营业执照或公司登记资料',
              'both': '客户询问台湾办公室及公司资质'}[pending['kind']]
    value.update(handoff=True, handoff_type='knowledge', handoff_reason=reason + '；已发送业务确认说明，请顾问接续核实并留意本轮其他未答问题。',
                 pending_event=None, next_check_at=None, next_check_minutes=None)
    service.save(row, value)
    if row.environment == 'live':
        from app.reception_v3.live import handoff_from_decision
        handoff_from_decision(db, row)
    else:
        row.controls = {**row.controls, 'human': True}
        service.control(row, 'stop')
    return True
