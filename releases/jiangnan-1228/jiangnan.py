"""China2Go TW product extension for the private 1.0 worker."""
from hashlib import sha256
import json
import re

ROUTE = "jiangnan_micro_5d"
TW_INBOXES = frozenset({128853, 142196, 152413, 152400, 151638})


def pause_this_round(row, decision):
    """Stop this round's optional touches without opting out a returning visitor."""
    if decision.get('stop_followup'):
        return True
    latest = next((m for m in reversed(row.messages) if m.get('direction') == 'incoming'
                   and not m.get('private')), {})
    for item in decision.get('need_evidence') or []:
        if (item.get('topic') != 'departure' or item.get('status') != 'undecided'
                or not latest.get('id') or item.get('message_id') != latest['id']):
            continue
        quote = item.get('quote') or ''
        if quote and quote in (latest.get('content') or '') and re.search(
                r'(?:暫無|暂无|暫時沒有|暂时没有|目前沒有|目前没有)\s*'
                r'(?:出遊|出游|出行|旅行|旅遊|旅游)(?:的)?(?:打算|計畫|计划|計劃)', quote):
            return True
    return False


def configuration(db):
    # Worker-only opt-in for the full TW catalog. Explicit subsets stay restricted.
    # Do not change API or pilot settings or add new entries to their catalogs.
    from app.reception_config import get_reception_configuration, setting_value
    from app.route_packages import ROUTE_PACKAGES, ROUTES
    config = get_reception_configuration(db)
    enabled = config['routing']['enabled_route_variants']
    default = ROUTE in enabled or set(enabled) == set(ROUTE_PACKAGES) - {ROUTE}
    if setting_value(db, 'tw_jiangnan_release', {}).get('enabled', default) is True:
        if ROUTE not in enabled:
            enabled.append(ROUTE)
        followup_rules({**config, 'routes': ROUTES})
    elif ROUTE in enabled:
        enabled.remove(ROUTE)
    return config


def followup_rules(bundle):
    route = bundle["routes"].get(ROUTE)
    if not route:
        return
    existing = {rule["id"] for rule in bundle["material_rules"]}
    for key in route["followup_policy"]["daily_sequence"]:
        group = route["groups"][key]
        rule_id = ROUTE + "_" + key
        if rule_id not in existing:
            bundle["material_rules"].append({
                "id": rule_id, "name": "江南五天 · " + key, "purpose": "followup",
                "enabled": True, "route_variants": [ROUTE], "any_labels": [],
                "scenario": "江南微包團，每日評估合適時選用，已提過的主題不重發。",
                "approved_text": group["text"], "asset_keys": group["assets"][:],
            })


def scope(db, row, bundle):
    if row.environment != "live" or ROUTE not in bundle["routes"]:
        return bundle
    from app.models import InboxBinding
    binding = db.get(InboxBinding, row.inbox_binding_id) if row.inbox_binding_id else None
    if binding and binding.tenant_id == 1 and binding.chatwoot_inbox_id in TW_INBOXES:
        return bundle
    bundle["routes"].pop(ROUTE)
    bundle["routing"]["enabled_route_variants"] = [
        k for k in bundle["routing"]["enabled_route_variants"] if k != ROUTE]
    bundle["material_rules"] = [
        r for r in bundle["material_rules"] if not r["id"].startswith(ROUTE + "_")]
    bundle.pop("digest", None)
    bundle["digest"] = sha256(json.dumps(bundle, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    return bundle
