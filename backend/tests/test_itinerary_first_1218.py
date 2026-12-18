from types import SimpleNamespace
import pytest
from app import material_library as lib
from app.reception_v3 import service as s

ALI='tibet_ali_15d'
MAP='ali15_map'

@pytest.fixture
def case(monkeypatch):
    row=SimpleNamespace(controls={'route_variant':ALI},memory={},inbox_binding_id=1,conversation_state_id=None,
                        messages=[],virtual_now='2026-12-18T03:55:15Z',environment='live')
    spec={'name':'Ali', 'introduction_sequence':['itinerary_overview'],
          'groups':{'itinerary_overview':{'text':'亮點','assets':[MAP]}}}
    bundle={'routes':{ALI:spec},'intake':dict(enabled=True,question='幾位？',options=['2'],wait_seconds=30)}
    assets=[dict(key=MAP,routes=[ALI],content_group_key='itinerary_overview',
                 media_id=198,media_hash='hash',content_type='image')]
    monkeypatch.setattr(lib,'tenant_for_session',lambda *_:1)
    monkeypatch.setattr(lib,'candidate_materials',lambda *_:assets)
    monkeypatch.setattr(lib,'resolve_materials',lambda *_:[dict(content_type='image',asset_key=MAP,media_id=198)])
    return row,bundle,assets

def test_intake(case):
    row,b,_=case
    v={}
    assert s.begin_intake(row,v,b,ALI,db=object())
    assert [m['content_type'] for m in row.messages]==['image','text','input_select']
    s.save(row,v)
    for msg in row.messages:
        assert not s.state(row).get('intake_deadline')
        s.complete_delivery(row,msg['id'],'read')
    assert s.state(row)['intake_deadline']

@pytest.mark.parametrize('status',['read','sent','delivered','cancelled','draft','failed'])
def test_receipts(case,status):
    row,b,_=case
    row.messages=[dict(direction='outgoing',status=status,media_id=198)]
    assert bool(s.first_look(None,row,b,ALI))==(status in ('draft','failed','cancelled'))

@pytest.mark.parametrize('name',['beijing_micro_5d','yunnan_tw_8d','harbin_tw_9d',''])
def test_other_destinations(case,name):
    row,b,_=case
    b['routes'][name]=b['routes'][ALI]
    assert not s.first_look(None,row,b,name)

def test_mismatched_asset(case):
    row,b,a=case
    a[0]['routes']=['peach_11d_2027']
    assert not s.first_look(None,row,b,ALI)
    a[0].update(routes=[ALI],content_group_key='hotel')
    assert not s.first_look(None,row,b,ALI)

def test_missing_material(case,monkeypatch):
    row,b,_=case
    def no_file(*args):raise ValueError('material_unavailable')
    monkeypatch.setattr(lib,'resolve_materials',no_file)
    assert not s.first_look(None,row,b,ALI)

@pytest.mark.parametrize('m,expected',[({'is_trip_quote':True},True),({'script_id':'price_july'},True),
    ({'quote_options':['a','b']},True),({'text':'機票另計'},False)])
def test_price_kind(m,expected):
    assert s.quote_for_preview(m)==expected

