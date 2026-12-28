"""Resolve an Ali campaign opener chosen at the end of an introduction.

Only match the model's *whole* prepared message, never a customer's wording.
The owner, clock, catalog, approval checks and five-part renderer stay shared.
"""
import re
import unicodedata


def _normalized(text):
    text = unicodedata.normalize('NFKC', text or '')
    text = re.sub(r'[\s!~,。、「」“”"]', '', text)
    text = re.sub(r'[六6][人位]', '6位', text)
    return (text.replace('2天', '兩天').replace('每團', '一團')
            .replace('照顧到', '照顧').replace('跟你分享', '跟您分享'))


def same_opener(text, approved):
    return bool(text) and _normalized(text) == _normalized(approved)


def selected(context, decision, ali, rule_id, captions, pictures):
    if (not context or context.get('event') != 'introduction_completed'
            or context.get('route_variant') != ali or context.get('buffered_questions')
            or decision.get('action') != 'reply' or decision.get('route_choice') != 'unchanged'
            or len(decision['messages']) != 1
            or any(decision.get(k) for k in ('interrupt', 'start_introduction', 'opt_out',
                'notify_contact', 'stop_followup', 'reference_introduction_route', 'followup_topic',
                'company_inquiry', 'answer_before_introduction'))):
        return False
    m, = decision['messages']
    refs = {r for r in (m.get('script_id'), m.get('material_rule_id')) if r}
    return (m.get('purpose') == 'reply' and m.get('route') in ('', ali)
            and not any(m.get(k) for k in ('quote_options', 'is_trip_quote', 'alternative_offer_route',
                                             'alternative_source_message_id', 'question_topic'))
            and refs <= {'followup_kora', rule_id}
            and set(m['asset_keys']) <= set(pictures)
            and len(set(m['asset_keys'])) == len(m['asset_keys'])
            and (same_opener(m['text'], captions[0]) or bool(refs) and not m['text'].strip()))


def resolve(row, bundle, context, materials, labels, rule_id, route, pictures):
    """Check the same approved bindings both in the snapshot and at execution."""
    from app.reception_v3.material_rules import eligible_rules
    rules = [r for r in eligible_rules(bundle, list(materials.values()), route, labels,
             'silence_due', row.messages, row.memory) if r['id'] == rule_id]
    if len(rules) != 1:
        return
    rule, = rules
    if (rule.get('purpose') != 'followup' or rule.get('route_variants') != [route]
            or rule.get('asset_keys') != pictures):
        return
    offered = {m['key']: m for m in context.get('available_materials', [])}
    if any(k not in offered or route not in offered[k].get('routes', [])
           or any(offered[k].get(f) != materials[k].get(f) for f in ('media_hash', 'media_id', 'content_type'))
           for k in pictures):
        return
    source = (context.get('skills') or {}).get('material_rules', [])
    if [r for r in source if r['id'] == rule_id] != [rule]:
        return
    return rule
