"""Run the 35 cases against current permit and model-trace contracts.

The historical suite is run unchanged and archived separately. Import the
unaffected cases verbatim and use the same original inputs for the four
cases below. Current product data is additionally checked by test_winter.py.
"""
import json

import pytest

from test_winter_spring_20261017 import (
    NOW, SPECIALS, TEN, departure_quote, final, model, runtime, runtime_context, winter_catalog,
    test_cny_month_returns_choices_without_authorizing_monthwide_price,
    test_winter_normal_price_and_full_year_limits,
    test_pending_winter_is_reviewable_but_not_authorized_for_activation,
    test_configuration_update_is_narrow_and_idempotent,
    test_bare_month_is_persisted_without_selecting_a_cheaper_date,
    test_negative_or_hypothetical_months_are_not_profile_facts,
    test_late_month_pauses_unsent_intro_before_model_and_resumes_ordinary_question,
    test_normal_question_does_not_pause_sop,
    test_all_winter_media_resolve_in_isolated_catalog_without_production_activation,
    test_seasonal_accommodation_does_not_send_rongbuk_photos_in_winter_or_unknown_dates,
)


@pytest.mark.parametrize('route,day,amount', [(r, *v) for r, v in SPECIALS.items()])
def test_exact_cny_dates_override_weekday_winter_and_holiday_but_not_other_dates(route, day, amount):
    bundle = winter_catalog()
    result = departure_quote(bundle, route, day, '', NOW, party_size=2, group_type='shared')
    assert result['status'] == 'quoted' and result['price_cny'] == amount
    assert result['departure_examples'] == [day] and result['special_departure']
    assert 'single_supplement_cny' not in result
    assert result['script_id'] in {s['id'] for s in bundle['routes'][route]['fixed_answers']}
    assert departure_quote(bundle, route, '2027-02-07', '', NOW)['status'] == 'holiday'
    assert departure_quote(bundle, route, day, '', NOW, group_type='private')['status'] == 'advisor'
    assert departure_quote(bundle, route, day, '', NOW, party_size=7)['status'] == 'advisor'
    assert departure_quote(bundle, route, day.replace('2027', '2028'), '', NOW)['status'] == 'unavailable'

    # A short permit lead time needs a document question while identity is
    # unknown. Only a verified permit obligation warrants the legacy handoff.
    late = '2027-01-25T00:00:00Z'
    unknown = departure_quote(bundle, route, day, '', late)
    assert unknown['status'] == 'ask_document' and unknown['traveler_permit_status'] == 'unknown'
    profile = {'_traveler_documents': {'scope': 'self', 'residence': 'taiwan', 'document': 'taiwan_permit'}}
    assert departure_quote(bundle, route, day, '', late, traveler_profile=profile)['status'] == 'ask_document'
    profile['_traveler_documents']['evidence'] = [{'message_id': 'u1', 'quote': '我用台胞證'}]
    confirmed = departure_quote(bundle, route, day, '', late, traveler_profile=profile)
    assert confirmed['status'] == 'advisor' and confirmed['traveler_permit_status'] == 'required'
    for checked in (unknown, confirmed):
        assert 'price_cny' not in checked and 'script_id' not in checked
    profile = {'_traveler_documents': {'scope': 'self', 'residence': 'hong_kong', 'document': 'home_return',
                                        'evidence': [{'message_id': 'u2', 'quote': '我用香港回鄉證'}]}}
    exempt = departure_quote(bundle, route, day, '', late, traveler_profile=profile)
    assert exempt['status'] == 'quoted' and exempt['traveler_permit_status'] == 'exempt'
    assert exempt['price_cny'] == amount and exempt['departure_examples'] == [day]
    assert exempt['script_id'] == result['script_id'] and exempt['special_departure']


def test_april_is_checked_before_first_model_call_and_closed_intro_rejected(monkeypatch):
    c = runtime_context(TEN)
    c['messages'] = [{'direction': 'incoming', 'content': '4月'}]
    text = '四月推薦桃花，出發到4/10。'
    requests = model(monkeypatch, [final(route_variant=TEN, start_introduction=True),
        final(route_variant=TEN, interrupt=True, messages=[{'text': text}])])
    decision, logs, _ = runtime.run_agent(c)
    # Since introduction of context budgeting, each call has a budget entry
    # followed by its model record. Verify the entire order, not any rejection.
    assert [entry['node'] for entry in logs] == ['context_budget', 'reception_v3'] * 2
    assert logs[1]['status'] == 'quote_rejected' and '未開放' in logs[1]['validation_error']
    assert logs[3]['status'] == 'completed'
    assert len(requests) == 2
    task = next(json.loads(m['content']) for m in requests[0]['messages']
                if m['role'] == 'user' and m['content'].startswith('{') and '"departure_review"' in m['content'])
    assert task['departure_review']['route'] == TEN
    assert task['departure_review']['result']['status'] == 'unavailable'
    assert task['departure_review']['result']['reason_code'] == 'season_closed'
    assert decision['profile']['departure_window'] == '4月'
    assert decision['profile']['_departure_check']['result']['status'] == 'unavailable'
    assert not decision['start_introduction']
    assert decision['interrupt'] and decision['route_variant'] == TEN
    assert [m['text'] for m in decision['messages']] == [text]
