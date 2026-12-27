"""One-shot acceptance of the exact installed worker, with no database, model or channel access."""
from copy import deepcopy
from datetime import date, timedelta
from hashlib import sha256
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
from types import SimpleNamespace


NINE, ELEVEN = 'peach_9d_2027', 'peach_11d_2027'
DAYS = ('03-27', '03-28', '03-29', '04-02', '04-03', '04-04', '04-05', '04-09', '04-10')
TODAY = '2026-12-27T00:00:00+00:00'
EXPECTED = {NINE: 10780, ELEVEN: 12780}
CONDITIONS = {'en': 'single supplement', 'zh-Hans': '单房差', 'zh-Hant': '單房差'}


def offline():
    if not (sys.flags.isolated and sys.dont_write_bytecode and __debug__):
        raise ValueError('isolated Python required')
    def disabled(*args, **kwargs):
        raise RuntimeError('network disabled')

    socket.socket.connect = socket.socket.connect_ex = socket.getaddrinfo = socket.create_connection = disabled
    for key in tuple(os.environ):
        if key.upper() not in ('SYSTEMROOT', 'WINDIR', 'PATH', 'TEMP', 'TMP', 'TMPDIR', 'LANG', 'LC_ALL'):
            del os.environ[key]
    os.environ.update(APP_PROFILE='evaluation', DATABASE_URL='sqlite://', OUTBOUND_MODE='disabled',
                      CHATWOOT_WRITE_ENABLED='false', LIVE_SOP_ENABLED='false', DEEPSEEK_API_KEY='',
                      GEMINI_FALLBACK_ENABLED='false', RECEPTION_ROUTE_UNDERSTANDING_ENABLED='false',
                      CUSTOMER_IMAGE_VISION_ENABLED='false', RELAY_BASE_URL='', RELAY_API_TOKEN='')


def exercise(root, config):
    # Allocate only the generic reception setting in a fresh SQLite memory database.
    # No customer accounts, credentials, previous chats, labels or live processors.
    sys.path.insert(0, str(root / 'backend'))
    from app import live_reply_worker, pilot, pilot_worker
    from app.models import AppSetting
    from app.db import engine, SessionLocal
    from app.config import settings
    from app.reception_v3 import service as stable
    from app.reception_pilot import service, skills, markets, market_release, seasonal_quotes, runtime
    from app.reception_pilot import fare_date_source
    from app.reception_pilot.route_understanding import DecisionContractError
    from app.reception_pilot.pilot_config import settings as prefs

    assert str(engine.url) == 'sqlite://' and not settings.outbound_enabled and not prefs.outbound_enabled
    assert not settings.live_sop_enabled and not prefs.reception_route_understanding_enabled
    assert not prefs.gemini_fallback_enabled and not prefs.customer_image_vision_enabled
    assert pilot.ENGINE == 'pilot3' and stable is not service and settings is not prefs
    assert live_reply_worker.__file__ and pilot_worker.__file__
    AppSetting.__table__.create(engine)
    with SessionLocal() as db:
        if config is not None:
            db.add(AppSetting(key='route_reception_config', value=config))
            db.commit()
        bundle = skills.compile_skills(db)
        assert not pilot.read(db)
    initial = deepcopy(bundle)
    inbox = SimpleNamespace(id=1, tenant_id=1, chatwoot_inbox_id=1)
    actual = dict(cards=0, calendars=0, repriced=0, blocked_replays=0, routes=0, menus=0, original_routes=len(bundle['routes']),
                  bookings=0, model_calls=0, customer_sends=0, production_database=False,
                  worker_release=service.RUN_RELEASE, assembled_incumbent_release=stable.release_id())
    for products in ([NINE], [ELEVEN], [NINE, ELEVEN]):
        for locale, solo in CONDITIONS.items():
            # Prepare hypothetical views only. Never save or publish a market.
            args = market_release.Selection(inbox_binding_id=1, revision=0, market='au_page', locale=locale,
                                            products=products, channels=[], followup_enabled=False)
            review = market_release._prepare(inbox, args, bundle)
            market_release._recheck(inbox, review, bundle)
            plan = markets.project(bundle, 'au_page', locale, approval=review)
            assert list(plan['routes']) == products and set(review['shared_rates']) == set(products)
            assert not plan['lead_capture']['channels'] and not plan['silence']['enabled']
            assert not plan['common_scripts'] and not plan['material_rules'] and not plan.get('photos')
            actual['menus'] += 1
            for route in products:
                spec = plan['routes'][route]
                assert spec['rate_service'] == 'chinese_guide' and spec['party_pricing_enabled']
                assert spec['departure_availability']['ranges'] == [[x, x] for x in DAYS]
                assert spec['departure_availability']['minimum_notice_days'] == 45
                actual['routes'] += 1
                base = EXPECTED[route]
                for count, group, delta in [(1,'shared',0), (2,'shared',0), (3,'shared',0), (4,'shared',-200),
                                            (5,'shared',-200), (6,'shared',-400), (4,'private',200), (6,'private',-400)]:
                    profile = dict(party_size=count, group_type=group, reply_locale=locale)
                    row = SimpleNamespace(memory=profile, controls={'route_variant': route}, messages=[],
                                          virtual_now=TODAY, inbox_binding_id=None, conversation_state_id=None,
                                          environment='playground')
                    script = f'price_{group}_{count}'
                    decision = runtime.Decision(route_variant=route, messages=[
                        dict(script_id=script, include_itinerary=False)]).model_dump()
                    _, (receipt,) = service.parts_for(None, row, plan, decision)
                    text = receipt['content']
                    assert receipt['party_quote']['route'] == route and receipt['party_quote']['party_size'] == count
                    assert f'{base+delta:,}' in text and (solo in text) == (count == 1)
                    label = {'zh-Hans': f'按 {count} 位测算', 'zh-Hant': f'按 {count} 位試算',
                             'en': f'Based on {count} ' + ('traveller' if count == 1 else 'travellers')}[locale]
                    assert text.count(label) == 1 and (locale != 'en' or '(indicative)' in text)
                    origin = {'zh-Hans': '抵达林芝参团', 'zh-Hant': '抵達林芝參團', 'en': 'arrival dates in Nyingchi'}
                    assert origin[locale] in text
                    actual['cards'] += 1
                    prior = dict(profile, departure_date_start='2027-03-28', departure_date_end='2027-03-28')
                    for changed in ('2027-03-20', '2027-04-08', '2027-10-02', '2027-04-05'):
                        row.memory = dict(prior)
                        row.messages = [dict(id='q', direction='incoming', content=changed + ' ?')]
                        ctx = dict(skills=plan, profile=prior, messages=row.messages, buffered_questions=row.messages,
                                   event='customer_message', now=TODAY, route_variant=route)
                        fare_date_source.remember(row.memory, ctx)
                        assert row.memory['departure_date_start'] == '2027-03-28'
                        if changed[5:] in DAYS:
                            _, (revised,) = service.parts_for(None, row, plan, decision)
                            assert changed in revised['content'] and '2027-03-28' not in revised['content']
                            assert not service.stale_quote_marker(None, row, revised, plan, TODAY)
                            actual['repriced'] += 1
                        else:
                            try:
                                service.parts_for(None, row, plan, decision)
                            except DecisionContractError as exc:
                                assert 'party_quote_not_validated' in str(exc)
                                actual['blocked_replays'] += 1
                            else:
                                raise AssertionError('outdated fare was renderable')
                for month in (3, 4, 10):
                    for day in range(1, 31 if month == 4 else 32):
                        asked = date(2027, month, day).isoformat()
                        check = seasonal_quotes.departure_quote(plan, route, asked, asked, TODAY,
                                                               party_size=2, group_type='shared')
                        assert check.get('inventory_confirmed') is not True
                        assert (check['status'] == 'not_seasonal') == (asked[5:] in DAYS)
                        if asked[5:] in DAYS:
                            assert check['party_terms']['reference_scripts'] == {'shared': 'price_shared_2'}
                        actual['calendars'] += 1
                for notice in (44, 45, 46):
                    first = '2027-03-27'
                    now = (date.fromisoformat(first) - timedelta(days=notice)).isoformat() + 'T01:00:00+00:00'
                    ask = seasonal_quotes.departure_quote(plan, route, first, first, now, party_size=2, group_type='shared')
                    assert (ask['status'] == 'not_seasonal') == (notice >= 45)
                    actual['calendars'] += 1
                for count, group in ((5, 'private'), (7, 'shared'), (2, 'private')):
                    ask = seasonal_quotes.departure_quote(plan, route, '2027-03-27', '2027-03-27', TODAY,
                                                         party_size=count, group_type=group)
                    assert not ask['party_terms']['reference_scripts']
                    actual['calendars'] += 1
    assert actual['cards'] == 96 and actual['calendars'] == 1176 and bundle == initial
    assert actual['repriced'] == 96 and actual['blocked_replays'] == 288
    return actual


if __name__ == '__main__':
    offline()
    runtime, config_path, expected = sys.argv[1:]
    root = Path(runtime).resolve(strict=True)
    assert (root / 'backend/app/reception_pilot/build_identity.py').is_file()
    assert not (root / 'backend/data/app.db').exists() and not (root / 'backend/.env').exists()
    assert config_path in ('stdin', '-')
    if config_path == 'stdin':
        install = Path('/opt/china2go-ai')
        assert root.parent.parent == install / 'releases'
        assert os.geteuid() != 0 and not os.access(root, os.W_OK)
        assert not os.access(root / 'backend/app/reception_pilot/service.py', os.W_OK)
        assert not any((install / name).exists() for name in ('backend', 'data', 'backups', '.env', 'deploy.lock'))
        assert not os.access('/etc/china2go-ai', os.R_OK)
        assert {p.name for p in install.iterdir()} == {'venv', 'releases'}
        assert {p.name for p in root.parent.parent.iterdir()} == {root.parent.name}
        payload = sys.stdin.buffer.read(4 * 1024 * 1024 + 1)
        assert 0 < len(payload) <= 4 * 1024 * 1024
    else:
        payload = b''
    assert sha256(payload).hexdigest() == expected
    base = Path.cwd()
    with tempfile.TemporaryDirectory() as scratch:
        try:
            os.chdir(scratch)
            report = exercise(root, json.loads(payload) if payload else None)
            report['isolated_mounts'] = config_path == 'stdin'
            print(json.dumps(report, sort_keys=True))
        finally:
            os.chdir(base)
