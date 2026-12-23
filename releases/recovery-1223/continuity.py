"""Patch the installed 1.0 consultation contract, not the shared API or playground."""
import inspect


def _short_answer(context):
    """Return evidence only for a complete, unambiguous customer turn."""
    if context.get('event') != 'customer_message':
        return None, None
    pending = context.get('buffered_questions') or []
    if len(pending) != 1 or not isinstance(pending[0], dict):
        return None, None
    current = pending[0]
    history = [m for m in context.get('messages', []) if not m.get('private')]
    if (not history or not current.get('id') or history[-1].get('id') != current['id']
            or history[-1].get('direction') != 'incoming'
            or history[-1].get('content_type','text') != 'text'
            or current.get('content') != history[-1].get('content')):
        return None, None
    quote = (current.get('content') or '').strip()
    value = re.sub(r'\s+', '', quote).rstrip('。！!~～')
    citation = {'message_id': current['id'], 'quote': quote}
    if value in ('瞭解','了解','了解了','收到','明白','知道了','謝謝','谢谢','好的','好的謝謝','好的谢谢'):
        return 'ack', citation
    if re.fullmatch(r'(?:這次|这次|這趟|这趟)?(?:我(?:是|就)?)?(?:自己)?'
                    r'(?:單人|单人|獨自|独自|[一1１][個个]?人)(?:旅遊|旅游|旅行|去|出發|出发|參加|参加|報名|报名)', value):
        return 'solo', citation
    previous = next((m for m in reversed(history[:-1]) if m.get('direction') == 'outgoing'
                     and m.get('status') in DELIVERED and m.get('content')), {})
    if (previous.get('question_topic') in ('party', 'companions')
            and re.fullmatch(r'(?:我(?:自己)?)?(?:1|１|一)[個个]人|單人|单人', value)
            and not re.search(r'單房|单房|幾歲|几岁|兒童|儿童|小孩|素食|護照|护照',previous.get('content',''))):
        return 'solo', citation
    return None, None


def _one_person(profile):
    return (profile.get('party_size') == 1 and not profile.get('party_size_range')
            and not profile.get('party_size_min')
            and (profile.get('_party_evidence') or {}).get('kind') == 'actual')


def _focus(context, needs, asked, known):
    kind, evidence = _short_answer(context)
    profile = context.get('profile') or {}
    solo = kind == 'solo' or _one_person(profile)
    if kind == 'solo':
        for topic in ('party','companions'):
            needs[topic] = dict(topic=topic, status='known', **evidence)
    if solo:
        known.update(('party','companions'))
    if context.get('event') in ('customer_message','interaction_due','introduction_completed'):
        last = next((m for m in reversed(context.get('messages', []))
                    if not m.get('private') and m.get('direction') == 'outgoing'
                    and m.get('status') in DELIVERED and m.get('content')), {})
        topic = last.get('question_topic')
        if topic in ('party','companions','departure') and asked.get(topic) == last.get('id'):
            known.add(topic)
    guidance = ''
    if kind == 'ack':
        guidance = '客戶僅表示收到，簡短承接，不復述費用或行程，可問一個未問過的小問題。'
    if solo:
        guidance = ('本輪已明確單人，按needs引用客人原話記錄人數與同行狀況。' if kind == 'solo' else
                    '上次已確認單人，若客人本輪更正依新資訊。')
        guidance += '一人不再問人數、家人或朋友。先回應新需求，勿重播上一答。'
    return guidance


def _continuity_error(decision, context):
    event = context.get('event')
    if (event not in ('customer_message','interaction_due','introduction_completed')
            or decision.get('action') != 'reply' or decision.get('opt_out')):
        return
    kind, evidence = _short_answer(context)
    profile = context.get('profile') or {}
    changes = decision.get('profile') or {}
    solo = kind == 'solo' or (
        changes.get('party_size') == 1 and (decision.get('party_evidence') or {}).get('kind') == 'actual'
    ) or (_one_person(profile) and not any(
        k in changes and changes[k] != profile.get(k) for k in PARTY_FIELDS))
    if not (solo or kind or event == 'interaction_due'):
        return
    # Direct questions and requests for a recap remain answerable. Only compare
    # delivered public text, never a draft, a failed submission or an internal note.
    recent = [m.get('content','') for m in context.get('messages', [])
              if not m.get('private') and m.get('direction') == 'outgoing'
              and m.get('status') in DELIVERED and m.get('content')][-4:]
    for part in decision.get('messages', []):
        text = part.get('text') or ''
        topic = part.get('question_topic')
        if solo and (topic in ('party','companions') or re.search(
                r'(?:家人.{0,8}朋友|朋友.{0,8}家人|跟誰|跟谁|和誰|和谁|幾位一起|几位一起|幾人同行|几人同行)'
                r'[^。！!\n？?]{0,24}[？?]', text)):
            return '客人已確認獨自出行，勿再問人數或同行者。針對單人需求簡短回應，不重列費用。'
        if not kind and event != 'interaction_due':
            continue
        compact = lambda s: re.sub(r'[\W_]+', '', s)
        sentences = lambda s: {compact(v) for v in re.split(r'[。！!？?\n]', s) if len(compact(v)) >= 10}
        questions = lambda s: {compact(v) for v in re.findall(r'([^。！!？?\n]+)[?？]', s)
                               if len(compact(v)) >= 5}
        if any(questions(text) & questions(old) or len(sentences(text) & sentences(old)) >= 2
               or (len(compact(text)) >= 14 and compact(text) == compact(old)) for old in recent):
            return '本輪重複了剛發過的問題或段落。只承接新資訊，省去回顧。若是沉默互動且無新問題，選wait。'
        if kind == 'ack' and len(text) > 90 and len(set(re.findall(r'\d[\d,]{2,}', text))
                & set(re.findall(r'\d[\d,]{2,}', '\n'.join(recent)))) >= 2:
            return '客人只是表示了解，不重列剛解釋的費用。簡短接話或問一個新問題。'


def patch_consultation(source):
    def replace(old, new):
        nonlocal source
        if source.count(old) != 1:
            raise ValueError('Unexpected consultation anchor: ' + old[:46])
        source = source.replace(old, new)
    replace('    return {\'needs\': needs, \'asked\': asked,',
            "    focus = _focus(context, needs, asked, known)\n    return {'needs': needs, 'asked': asked,")
    replace('else INSTRUCTION) + ali_advice(context)', 'else INSTRUCTION) + focus + ali_advice(context)')
    replace('    fresh = answered_party(context)', '''    fresh = answered_party(context)
    kind, solo = _short_answer(context)
    if kind == 'solo':
        fresh = (1, solo)''')
    replace("        if len(others) < 8:", """        if kind == 'solo':
            others = [n for n in others if n['topic'] != 'companions']
            if len(others) > 6:
                return '僅保留本輪真實的新需求，勿重填歷史狀態。'
            others.append(dict(topic='companions', status='known', **citation))
        if len(others) < 8:""")
    replace('    evidence = decision.get(\'party_evidence\')', '''    error = _continuity_error(decision, context)
    if error:
        return error
    evidence = decision.get('party_evidence')''')
    return source + '\n\n' + '\n\n'.join(inspect.getsource(f) for f in (
        _short_answer, _one_person, _focus, _continuity_error))
