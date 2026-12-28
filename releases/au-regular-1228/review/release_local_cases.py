from test_combined import lane
from app.reception_pilot import market_release as market, skills, service
from app.models import InboxBinding
from app import pilot_market
import json

SCOPE = dict(tenant_id=1, id=4, chatwoot_inbox_id=150774)
PRODUCTS = ['peach_9d_2027','peach_11d_2027','tibet_overview_10d','tibet_linzhi_8d','tibet_essence_8d','tibet_winter_8d']

def test_review(lane):
    inbox = InboxBinding(**SCOPE)
    compiled = skills.compile_skills(lane)
    for version in (1, 2):
        products = PRODUCTS[:2] if version == 1 else PRODUCTS
        selection = market.Selection(inbox_binding_id=inbox.id, revision=version-1,
            market='au_page', locale='en', products=products, channels=[], followup_enabled=False)
        plan = market._prepare(inbox, selection, compiled)
        market._recheck(inbox, plan, compiled)
        assert plan['shared_rates'] == PRODUCTS[:2]
        print('digest',version,plan['digest'],plan['source'],flush=True)
        if version == 1:
            assert plan['digest']=='4d219d029eeaa12ed1c15d149a8e9c0bb13430bb1182ebfe4e551ecf71b6cf95'
        else:
            assert len(plan['preview']) == 6
            assert [x['product'] for x in plan['preview'] if x['auto_quote']] == PRODUCTS[:2]
