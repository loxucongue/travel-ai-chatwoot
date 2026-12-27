"""Scope the public, indicative part of a legacy price note to its approved source."""
from hashlib import sha256
import re

from app.reception_v3.markets import reply_locale


# Only this reviewed source has a separately identified public rate sentence.
# Use its exact price text once. A later edit must be reviewed before extraction.
CARDS = {
    'yunnan_tw_8d': {
        'source': 'price_policy',
        'digest': '8d2aebc34bf4496770690740dcb99d1bfded744c8772dd7589616594cc759ad9',
        'locale': 'zh-Hant',
        'limit': 6,
        'excluded': {'yunnan_request_kind': ('custom', 'large', 'sensitive')},
        'notice': ('以上是一般日期的成人標準團參考，按實際團期確認。'
                   '春節、五一、十一及兒童、包團或訂製行程需另外核價。'),
        'traveler_basis': 'adult_reference',
        'usage': ('只供1～6位標準團一般日期的成人單價參考。兒童、青少年沒有適用費率或年齡界線，'
                  '先核對年齡與住宿條件，不承諾與成人同價或不同價。特殊假期、獨團和訂製另核。'
                  '詢問機票、房差或個人總額時不代替單項說明。'),
    },
}

SCRIPT = 'price_standard_reference'


def card(route, spec):
    rule = CARDS.get(route)
    if not rule or spec.get('seasonal_pricing') or spec.get('party_pricing'):
        return None
    fact = route + '.' + rule['source']
    group = spec.get('groups', {}).get(rule['source']) or {}
    text = group.get('text') or ''
    if (sha256(text.encode()).hexdigest() != rule['digest'] or fact not in (group.get('evidence') or [])
            or [f.get('text') for f in spec.get('facts', []) if f.get('id') == fact] != [text]):
        return None
    return dict(id=SCRIPT, status='active', name='標準團參考價', topics=['price'], fact_ids=[fact],
                answer_text=f"【{spec['name']}】\n{text.partition('。')[0]}。\n{rule['notice']}",
                party_size_max=rule['limit'], usage_note=rule['usage'], asset_ids=[])


def publish(route, spec):
    if not any(s.get('id') == SCRIPT for s in spec['scripts']) and (approved := card(route, spec)):
        spec['scripts'].append(approved)


def public_action(bundle, route, profile):
    """Expose the same reviewed card as delivery. Do not choose it for the customer."""
    spec = bundle['routes'].get(route) or {}
    enabled = bundle.get('routing', {}).get('enabled_route_variants')
    if (spec.get('enabled', True) is True and spec.get('status', 'active') == 'active'
            and (enabled is None or route in enabled) and (card := reference(bundle, route, profile))):
        return dict(route=route, script_id=card['script_id'], include_itinerary=False)
    return None


def public_terms(bundle, route, profile):
    """Expose the same executable action and eligibility in drafting and repair."""
    if action := public_action(bundle, route, profile):
        return dict(message=action, eligibility=CARDS[route]['usage'])
    return {}


# An explicit assignment of one fare to another traveler is a price claim
# even without digits. Only check outgoing assertions under a scoped rate
# card. Neither the customer's wording nor an age determines eligibility.
_MINOR = r'(?:青少年|小朋友|[兒儿]童|孩子|未成年[人]?)'
_ADULT_RATE = (r'(?:(?:按|比照|以|收取)成人(?:[團团][費费]|[價价])'
               r'|(?:跟|和|與|与)成人同[價价])')
_ASSIGNED_RATE = re.compile(
    rf'{_MINOR}(?:的)?(?:[^。！？!?\n，,；;]{{0,24}}[，,]\s*(?:[團团][費费]|[價价]格)|[團团][費费])?'
    rf'(?:都|也|一律|[會会]|均|是){{0,2}}{_ADULT_RATE}(?:收[費费]|[計计][費费算])?(?=$|[，,。！!；;])')


def unsupported_traveler_rate(decision, bundle, route, profile):
    """Only an approved per-traveler policy could establish rate equivalence."""
    from app.reception_v3.consultation import _CONDITIONAL

    if bundle.get('market'):
        return None
    for i, message in enumerate(decision['messages']):
        text = message.get('text')
        if not text or message.get('budget'):
            continue
        targets = [message['route']] if message.get('route') else [route, profile.get('discussion_route')]
        for product in targets:
            rule = CARDS.get(product) or {}
            if not (rule.get('traveler_basis') == 'adult_reference' and product in bundle['routes']):
                continue
            for sentence in re.findall(r'[^。！？!?\n]+[。！？!?]?', text):
                if not sentence.endswith(('?', '？')) and _ASSIGNED_RATE.search(_CONDITIONAL.sub('', sentence)):
                    return i, product
    return None


def reference(bundle, route, profile):
    rule = CARDS.get(route)
    spec = bundle['routes'].get(route) or {}
    if not rule or bundle.get('market') or reply_locale(bundle, profile) != rule['locale']:
        return {}
    count = profile.get('party_size') or profile.get('party_size_min')
    if (profile.get('party_size_range') or (count is not None and (type(count) is not int or not 1 <= count <= rule['limit']))
            or profile.get('group_type') == 'private' or profile.get('guest_segment') == 'custom'
            or any(profile.get(key) in restricted for key, restricted in rule['excluded'].items())):
        return {}
    source = card(route, spec)
    if not source or [s for s in spec.get('scripts', []) if s['id'] == SCRIPT] != [source]:
        return {}
    return dict(status='reference', script_id=SCRIPT, copy=source['answer_text'], terms=rule['digest'])
