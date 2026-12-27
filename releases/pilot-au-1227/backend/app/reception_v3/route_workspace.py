"""Manager's read-only view of a new consultation, without a customer or a model."""
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from app.reception_v3 import communication, markets
from app.reception_v3.party_quotes import seasonal_delivery
from app.reception_v3.seasonal_quotes import departure_quote
from app.reception_v3.skills import SkillRegistry, compile_skills
from app.route_packages import ROUTE_PACKAGES


# Display metadata only. Never infer market, service entitlement or prices from geography.
REGIONS = {
    '西藏': ('tibet_essence_8d', 'tibet_overview_10d', 'tibet_linzhi_8d', 'tibet_winter_8d',
           'tibet_ali_15d', 'peach_9d_2027', 'peach_11d_2027'),
    '北京': ('beijing_micro_5d',),
    '东北': ('harbin_tw_9d', 'harbin_winter_9d'),
    '云南': ('yunnan_tw_8d',),
}


def region(key, entry):
    return entry.get('destination') or next((k for k, v in REGIONS.items() if key in v), '未分区')


def snapshot(db, owner, inbox, market, locale, draft):
    now = datetime.now(ZoneInfo('Asia/Taipei'))
    base = compile_skills(db, now)
    controls = {}
    if market:
        book = communication.settings_for(db, owner, inbox)
        controls = {'market_preview': market, 'preview_locale': locale, '_market_draft': draft,
                    communication.KEY: communication.snapshot(book, market)}
    row = SimpleNamespace(controls=controls, environment='playground', memory={}, inbox_binding_id=inbox)
    bundle = markets.for_session(db, row, base)
    return now, base, bundle


def failure_item(row):
    """Only return catalogue IDs and fixed labels. Never forward error text or customer input."""
    item = {'session_id': row.session_id, 'id': row.id, 'created_at': row.created_at}
    logs = row.logs if isinstance(row.logs, list) else []
    quote = next((log for log in reversed(logs)
                  if isinstance(log, dict) and log.get('repair_kind') == 'party_quote'), None)
    if quote and row.failure_kind in (None, 'decision_contract'):
        route = quote.get('conflict_product')
        if isinstance(route, str) and route in ROUTE_PACKAGES:
            return {**item, 'route': route, 'section': 'price', 'reason': '报价校验未通过'}
        # A removed/unknown product must never point to a different route in the same turn.
        return {**item, 'route': '', 'section': 'summary', 'reason': '报价校验未通过'}
    route = row.decision_route or row.input_route
    reason = {'decision_contract': '接待决策未通过校验', 'transport': '模型请求失败',
              'optional_outreach_transport': '主动跟进请求失败'}.get(row.failure_kind, '运行异常')
    return {**item, 'route': route if route in ROUTE_PACKAGES else '', 'section': 'summary', 'reason': reason}


def pricing(spec):
    if spec.get('seasonal_pricing'):
        return 'seasonal'
    if spec.get('party_pricing') and spec.get('party_pricing_enabled'):
        return 'party'
    if any(s['id'] == 'price' for s in spec.get('scripts', [])):
        return 'fixed'
    return 'advisor'


def view(now, base, bundle, locale, draft):
    market = bundle.get('market')
    styles = bundle.get(communication.KEY)
    registry = SkillRegistry(bundle)
    items = []
    catalog = bundle['routes'] if market else ROUTE_PACKAGES
    for key, entry in catalog.items():
        spec = bundle['routes'].get(key)
        state = 'active' if spec else ('channel' if key in base['routes'] else 'disabled')
        method = registry.route_skill(key)
        source = spec or entry
        policy = pricing(spec or {})
        inherited = None
        if market and not draft:
            preview = markets.for_market(market['id'])
            if key in preview['markets'][market['id']].get('inherit_cny_pricing', []):
                inherited = {'required': preview['products'][key].get('price_revision'),
                             'current': markets.price_revision(key, base['routes'].get(key, {})),
                             'matched': policy == 'party'}
        info = {
            'key': key, 'name': source['name'], 'region': region(key, entry), 'state': state,
            'version': spec['version'] if spec else entry['package_version'],
            'pricing': policy if spec else 'inactive', 'inheritance': inherited,
            'method': registry.skills[method]['body'] if method else '',
            'rate': {k: source[k] for k in ('seasonal_pricing', 'party_pricing', 'departure_availability',
                                           'party_pricing_enabled', 'quote_policy') if source.get(k) is not None},
            'sequence': {k: source[k] for k in ('introduction_sequence', 'switch_introduction_sequence',
                'interval_seconds', 'initial_delivery_interval_seconds', 'intake', 'followup_policy',
                'routing_guidance', 'guidance', 'aliases', 'entry_comparison', 'large_party',
                'profile_labels', 'opening_text_in_introduction') if source.get(k) is not None},
        }
        if spec:
            info['texts'] = {'facts': spec['facts'], 'groups': spec['groups'], 'scripts': spec['scripts']}
            if policy == 'seasonal':
                info['delivery'] = seasonal_delivery(bundle, key, locale)
        items.append(info)
    return {
        'items': items, 'digest': bundle['digest'], 'as_of': now.date(), 'outbound': False,
        'market': market, 'locale': locale, 'has_copy': markets.has_copy(bundle, locale),
        'style': ({'revision': styles['revision'], **styles['styles'][styles['entry']]} if styles else None),
        'policies': {k: bundle[k] for k in ('reply', 'intake', 'lead_capture', 'silence', 'handoff', 'routing',
                     'interaction_followup', 'material_rules', 'common_scripts', 'service_knowledge')},
        'method': registry.skills.get('tibet-reception', {}).get('body', ''),
    }


def probe(bundle, now, key, locale, start, count, group):
    """Quote diagnostics only. Never reserve offers, personalize or simulate a booking."""
    spec = bundle['routes'][key]
    mode = pricing(spec)
    result = {}
    if spec.get('seasonal_pricing') or spec.get('departure_availability'):
        result = departure_quote(bundle, key, start, start, now.isoformat(), party_size=count, group_type=group)
        if mode == 'seasonal' or result['status'] != 'not_seasonal':
            if mode == 'seasonal' and not seasonal_delivery(bundle, key, locale)['actions']:
                return {'status': 'no_template', 'reason': '此语言没有分季报价模板，需核实后回复。'}
            return {k: result[k] for k in ('status', 'reason', 'reason_code', 'price_cny', 'price_kind',
                    'single_supplement_cny', 'group_type', 'total_price_cny', 'base_price_cny', 'discount_per_person_cny',
                    'private_supplement_per_person_cny', 'quote_script_id', 'script_id',
                    'traveler_permit_status', 'available_departures') if k in result}
    if mode == 'party':
        script = next((s for s in spec['scripts'] if s.get('quote_group_type') == group
                       and s.get('party_size_min') == count), None)
        if script:
            return {'status': 'quoted', 'script_id': script['id'], 'price_cny': script['price_cny'],
                    'reason': '人数价表参考值。余位和个人历史优惠需另核。'}
    if mode == 'fixed':
        return {'status': 'fixed', 'reason': '请在有效话术中核对固定报价及适用条件，不能按人数推算。'}
    return {'status': 'advisor', 'reason': '本范围没有适用的自动报价，需顾问核价。'}
