"""Apply the customer's explicit delivery preference at planning and dispatch."""
from pathlib import Path
from shutil import copyfile


def replace(file, anchor, replacement):
    source = file.read_text('utf8')
    if source.count(anchor) != 1:
        raise RuntimeError(f'picture overlay drift {file.name}: {anchor[:64]}')
    source = source.replace(anchor, replacement)
    compile(source, str(file), 'exec')
    file.write_bytes(source.encode('utf8'))


def apply(app: Path):
    folder = app / 'reception_v3'
    module = folder / 'picture_preference.py'
    if module.exists():
        raise ValueError('unexpected existing preference module')
    copyfile(Path(__file__).with_name(module.name), module)
    s = folder / 'service.py'
    anchor = 'from app.reception_v3 import alternative_followup\n'
    replace(s, anchor, anchor + 'from app.reception_v3 import picture_preference\n')
    anchor = 'def opening_parts(db, row, bundle, *, text_only=False):\n'
    replace(s, anchor, anchor + '    text_only = text_only or picture_preference.text_only(row.messages)\n')
    anchor = 'def first_look(db, row, bundle, route, materials=None):\n'
    replace(s, anchor, anchor + '    if picture_preference.text_only(row.messages):\n        return []\n')
    anchor = '    row.messages = [*row.messages, incoming]\n'
    replace(s, anchor, anchor + '    picture_preference.cancel_drafts(row, value)\n')
    anchor = 'def append_plan(row, value, parts, kind, interval, run_id=None, *, paragraphs=False):\n'
    replace(s, anchor, anchor + """    if any(picture_preference.blocked(p) for p in parts) and picture_preference.text_only(row.messages):
        parts = [p for p in parts if not picture_preference.blocked(p)]
""")
    anchor = 'def parts_for(db, row, bundle, decision, *, followup=False, followup_context=None):\n'
    replace(s, anchor, anchor + '    no_images = picture_preference.text_only(row.messages)\n')
    # Keep the route, rule, inventory and receipt checks intact. A daily
    # approved photo set is indivisible. Leave the next daily check intact.
    anchor = '    if series:\n        for index, caption in enumerate'
    replace(s, anchor, """    if no_images and followup and (series or any(
            m.get('material_rule_id') and m.get('asset_keys') for m in decision['messages'])):
        return route, []
""" + anchor)
    replace(s, '    ali_answer = not followup and route == content_route == ALI',
            '    ali_answer = not no_images and not followup and route == content_route == ALI')
    replace(s, '        if (full_quote and not followup and message.get(',
            '        if (full_quote and not no_images and not followup and message.get(')
    anchor = '            resolved = resolve_materials(db, [key], asset_route, tenant_id)'
    replace(s, anchor, """            if no_images and materials.get(key, {}).get('content_type') == 'image':
                continue
""" + anchor)
    anchor = '    return route, parts\n\n\ndef update_profile('
    replace(s, anchor, """    if no_images:
        parts = [p for p in parts if not picture_preference.blocked(p)]
        if (not parts and decision.get('action') == 'reply' and not followup
                and (followup_context or {}).get('event') == 'customer_message'
                and any(m.get('asset_keys') for m in decision['messages'])):
            parts = [{'content': '好的，我會用文字跟您說明。', 'content_type': 'text'}]
""" + anchor)
    anchor = '    part = drafts[0]\n'
    replace(folder / 'live.py', anchor, """    # Includes in-flight plans created by the previous worker.
    if service.picture_preference.cancel_drafts(row, value):
        service.save(row, value)
        db.commit()
        return
""" + anchor)
    anchor = "    messages = [{'role': 'system', 'content': prompt}]\n"
    replace(folder / 'runtime.py', anchor, """    from app.reception_v3 import picture_preference
    if picture_preference.text_only(context.get('messages')):
        prompt += ('\\n客人已明確要求不收圖片。本輪只用文字完整回答，勿引用或承諾圖片，'
                   '不要選圖片素材，include_itinerary=false。照常回答團期和報價，無須因拒圖而轉人工。')
""" + anchor)
