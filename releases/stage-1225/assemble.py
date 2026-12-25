"""Build 1.0 worker-only changes from the checked, mounted budget25 release."""
import hashlib
import json
from pathlib import Path
import sys

import interaction
import stage


def runtime(src):
    def change(before, after):
        nonlocal src
        if src.count(before) != 1:
            raise ValueError('Unexpected 1.0 anchor: ' + before[:60])
        src = src.replace(before, after)

    change("    current['pricing_evidence'] = pricing_evidence(context['skills'])",
           """    planning_topic = consultation.planning_answer(context)
    interaction_task = interaction_followup.task(context)
    light_turn = bool(planning_topic or interaction_task)
    current['pricing_evidence'] = {} if light_turn else pricing_evidence(context['skills'])""")
    change("    if context.get('now') and context.get('event') == 'customer_message':",
           "    if not light_turn and context.get('now') and context.get('event') == 'customer_message':")
    change('    prepared_quotes = prepared_group_quotes(context)',
           '    prepared_quotes = None if light_turn else prepared_group_quotes(context)')
    change("            if group_priced_routes:\n                request_messages = request_messages +",
           """            if light_turn:
                group_priced_routes = []
                seasonal_group_quotes = {}
            if group_priced_routes:
                request_messages = request_messages +""")
    # Keep internal date and availability calculations intact. Only change what needs to be said.
    change("    messages = [{'role': 'system', 'content': prompt}]",
           "    if light_turn:\n        current.pop('departure_review', None)\n"
           "    messages = [{'role': 'system', 'content': prompt}]")
    change('            interaction_task = interaction_followup.task(context)\n', '')
    change("            focus = reply_focus + _ali_pricing_hint(context, ali_checked)",
           """            focus = reply_focus + _ali_pricing_hint(context, ali_checked)
            if planning_topic:
                focus = consultation.planning_instruction(planning_topic)
            elif interaction_task:
                focus = interaction_task['instruction']""")
    change('            request_messages.append({\'role\': \'system\', \'content\': interaction_task[\'instruction\']\n'
           '                                     if interaction_task else ANSWER_SCOPE_INSTRUCTION + VALUE_FOLLOWUP_INSTRUCTION})',
           """            if not interaction_task:
                request_messages.append({'role': 'system', 'content': ANSWER_SCOPE_INSTRUCTION + VALUE_FOLLOWUP_INSTRUCTION})""")
    change("                         'skipped_prior_calendar': skipped_calendar, 'reused_pricing': large_prices,",
           """                         'skipped_prior_calendar': skipped_calendar, 'reused_pricing': large_prices,
                         'planning_answer': planning_topic, 'light_interaction': bool(interaction_task),""")
    change("            except (ValueError, TypeError) as exc:\n                if repaired:\n                    raise\n                repaired = True",
           """                if not repaired and consultation.planning_excess(decision, planning_topic):
                    repair_hint = consultation.planning_instruction(planning_topic)
                    raise ValueError('本輪僅補資料。保留已確認的需求證據，精簡為自然的接話，不要展開日期或價格條件。')
            except (ValueError, TypeError) as exc:
                if interaction_task:
                    repair_hint = interaction_followup.repair_hint(context)
                if repaired:
                    if interaction_task:
                        # Optional outreach: a second malformed draft must never go to the customer.
                        log.update(status='invalid_interaction', error_code=str(exc), skipped=True)
                        return (Decision(action='wait', reason='interaction_rejected_after_repair').model_dump(),
                                logs, combine_digests(*hashes))
                    raise
                repaired = True""")
    return src


BASE = {
    'runtime': ('a51defb3187ccdc768cd75d1b4602f64613a29912e6604a9d5b6bb6c322d6897', runtime),
    'consultation': ('288e7bfaec76098b058de93af5aff1b8cf069f91cc1824291bca9b4734f643fe', stage.patch),
    'interaction_followup': ('4069a19e6708530a8f5c3a83aebd68382986fc253e371ad9792144e5eeb24df0', interaction.patch),
}


def build(source, target):
    output = {}
    for name, (expected, patch) in BASE.items():
        path = 'reception_v3/' + name + '.py'
        data = (Path(source)/path).read_bytes()
        if hashlib.sha256(data).hexdigest() != expected:
            raise RuntimeError('Baseline mismatch ' + path)
        candidate = patch(data.decode('utf-8')).encode('utf-8')
        compile(candidate, path, 'exec')
        dest = Path(target)/path
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(candidate)
        output[path] = hashlib.sha256(candidate).hexdigest()
    return output


if __name__ == '__main__':
    print(json.dumps(build(*sys.argv[1:])))
