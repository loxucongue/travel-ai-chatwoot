"""Apply the same bounded decision contract before delivery, for every provider."""
from inspect import getsource


def _configured_followup(context):
    from app.reception_v3 import interaction_followup
    from app.reception_v3.post_quote import due
    return (context.get('event') == 'silence_due'
            and context['skills'].get('silence', {}).get('material_selection') == 'configured_rules'
            and not interaction_followup.task(context) and not alternative_followup.task(context)
            and not due(context))


def _output_guidance(context, current):
    if context.get('event') == 'customer_message' and not context.get('route_variant'):
        return ('若推薦一條具體產品，route_choice=recommend，profile.discussion_route填該線目錄ID，保留原route_variant。'
                '僅澄清需求、未推薦時用unchanged。人數下限不等於確切人數。')
    if not _configured_followup(context):
        return ''
    # Never change the full authorization snapshot consumed by parts_for.
    current['material_rules'] = [
        {**{k: v for k, v in r.items() if k != 'asset_keys'}, 'available_image_count': len(r['asset_keys'])}
        for r in context.get('material_rules', [])]
    return ('若選用跟進素材，只填一個本輪material_rules中的完整id到messages[0].material_rule_id，'
            'script_id留空，asset_keys=[]。系統按規則配圖，available_image_count=0時不承諾有圖。'
            '沿用核准原文可省略text。無合適素材可依任務純文字互動或wait。參考行程圖按專屬任務處理。'
            + ('有專屬跟進時依route_followup選下一階段，填頂層followup_checkpoint。'
               if current.get('route_followup') else ''))


def _recommendation_repair(context):
    return ('仅修正推荐字段。已推荐具体产品时，在profile对象内填discussion_route为你实际推荐的已启用线路ID，'
            '保留route_variant原值和start_introduction=false。若只在澄清包团等需求、尚未推荐具体产品，'
            '用route_choice=unchanged，不猜线路或人数，不替客户选线。人数下限不能写成确定人数。当前route_variant='
            + json.dumps(context.get('route_variant', ''), ensure_ascii=False)
            + '，可用线路ID=' + json.dumps(list(context['skills']['routes']), ensure_ascii=False))


def _followup_reference_view(decision, context):
    """Check only references. Never replace the original decision passed to service."""
    if decision['action'] != 'reply' or not _configured_followup(context):
        return decision
    from app.reception_v3 import service, route_followup
    from app.reception_v3.message_references import message_route
    if route_followup.reference_preview_allowed(context, decision):
        return decision
    bundle = context['skills']
    route = context.get('route_variant', '')
    messages = decision['messages']
    rules = {r['id']: r for r in context.get('material_rules', [])}
    catalog = {r['id'] for r in bundle.get('material_rules', [])}
    series = {r['id'] for r in bundle.get('material_rules', []) if r.get('kora_captions')}
    aliases = service._ali_topic_refs(bundle) if series else {}
    campaign = bool(series) and any(service._ali_series_reference(m, aliases, route) for m in messages)
    selected = campaign or any(m['asset_keys'] or m['material_rule_id'] or m['script_id'] in catalog
                               or m['script_id'] in rules for m in messages)
    if not selected:
        if route and decision['route_choice'] == 'unchanged':
            for m in messages:
                if (m['script_id'] and not m['route'] and not m['script_id'].startswith('price')
                        and message_route(bundle, m, route) != route):
                    raise ValueError('followup_cross_route_script')
        return decision
    if (decision['route_choice'] != 'unchanged' or decision['route_variant'] not in ('', route)
            or any(m['quote_options'] or m['is_trip_quote'] or (m['script_id'] or '').startswith('price')
                   or m['purpose'] != 'reply' or m['route'] not in ('', route)
                   or m['alternative_offer_route'] or m['alternative_source_message_id'] for m in messages)):
        raise ValueError('跟进素材不可混用其他线路、报价、邀联或转荐。')
    if route_followup.validation_error(decision, context):
        raise ValueError('按route_followup.policy.checkpoints选择下一阶段并填顶层followup_checkpoint，未配置则留空。')
    if route == service.ALI and decision['followup_checkpoint'] == 'daily':
        # The model sees no campaign captions. Rejoin only the marker of
        # an already eligible rule, without restoring excluded assets.
        eligible = {k: ({**r, 'kora_captions': True} if k in series else r) for k, r in rules.items()}
        matched = series and service._ali_approved_topics(messages, bundle, eligible)
    else:
        matched = service._recover_followup(messages, route, list(rules.values()), bundle)
    if matched:
        # Legacy models occasionally put a valid material ID in script_id.
        # Ignore only such aliases on the reference-check copy; delivery
        # still verifies all original fields, labels and media permissions.
        return {**decision, 'messages': [
            {**m, 'script_id': ''} if m['script_id'] in rules or m['script_id'] in aliases else m
            for m in messages]}
    if campaign:
        raise ValueError('阿里专属图文只适用于该线路已授权的每日跟进，选用时followup_checkpoint=daily。')
    if any(m['asset_keys'] or m['script_id'] in catalog or m['script_id'] in rules
           or m['material_rule_id'] and (m['material_rule_id'] not in rules or m['script_id'])
           for m in messages):
        raise ValueError('followup_requires_material_rule：原图或引用无法唯一匹配本轮已授权素材。')
    return decision


def _replace(source, old, new):
    if source.count(old) != 1:
        raise ValueError('Unexpected runtime source: ' + old[:70])
    return source.replace(old, new)


def patch_runtime(source: str) -> str:
    anchor = "    current['introduction_action_instruction'] = ACTION_INSTRUCTION\n"
    source = _replace(source, anchor, anchor + "    output_guidance = _output_guidance(context, current)\n")
    start = source.index('            # New tool evidence and contract corrections')
    end = source.index('            pricing_instruction_start', start)
    tail = source[start:end]
    source = _replace(source, tail, '')
    anchor = "            payload = {'model': settings.deepseek_vision_model"
    source = _replace(source, anchor, """            if output_guidance:
                request_messages.append({'role': 'system', 'content': output_guidance})
""" + tail + anchor)
    anchor = '            try:\n                decision = Decision.model_validate(_json_object(message'
    source = _replace(source, anchor, "            repair_hint = ''\n" + anchor)
    source = _replace(source, '                error = traveler_documents.reply_error(decision, context) or recommendation_contract_error(decision, context)',
                      """                error = traveler_documents.reply_error(decision, context)
                if not error:
                    error = recommendation_contract_error(decision, context)
                    if error:
                        repair_hint = _recommendation_repair(context)""")
    anchor = '            except (ValueError, TypeError) as exc:\n                if repaired:'
    source = _replace(source, anchor, """                try:
                    reference_decision = _followup_reference_view(decision, context)
                except ValueError:
                    repair_hint = ('保留原任务。若使用素材只选一个本轮material_rules.id，格式为'
                                   '{"messages":[{"material_rule_id":"本轮完整ID","asset_keys":[]}]}，'
                                   '勿用script_id代填、混入报价或邀联。不确定则wait。可用ID='
                                   + json.dumps([r['id'] for r in context.get('material_rules', [])], ensure_ascii=False))
                    raise
""" + anchor)
    source = _replace(source, """                                  '保留事实与业务判断，按以下schema修正字段和类型：\\n'
                                  + json.dumps(Decision.model_json_schema(), ensure_ascii=False)""",
                      """                                  + (repair_hint or '保留事实与业务判断，按以下schema修正字段和类型：\\n'
                                     + json.dumps(Decision.model_json_schema(), ensure_ascii=False))""")
    source = _replace(source, "                validate_references(decision, context['skills'], reply_route(",
                      "                validate_references(reference_decision, context['skills'], reply_route(")
    source += '\n\n' + '\n\n'.join(getsource(f) for f in (
        _configured_followup, _output_guidance, _recommendation_repair, _followup_reference_view))
    compile(source, 'runtime.py', 'exec')
    return source
