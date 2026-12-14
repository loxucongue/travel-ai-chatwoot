"""Offline production-module replay. Run with the 1.0 interpreter, no running service."""
import sys, os, shutil, tempfile, hashlib, json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

P = Path(__file__).resolve().parent
ROOT = P.parents[1] / ".offline"
assert __debug__
remote="--model" in sys.argv
if remote:
    import sqlite3
    ROOT=Path("/opt/china2go-ai")
    with sqlite3.connect("file:/opt/china2go-ai/backend/data/app.db?mode=ro",uri=True) as conn:
        cfg=conn.execute("select value from app_settings where key='route_reception_config'").fetchone()[0].encode()
else:
    cfg=(ROOT / "config.json").read_bytes()
assert (
    hashlib.sha256(cfg).hexdigest()
    == "7bb0e1eb75bbdd589101a32bd6f2c3fd4d417ddaf94474a06dd29159f8b151f0"
)
R = "harbin_tw_9d"
os.environ.update(
    APP_PROFILE="evaluation",
    OUTBOUND_MODE="disabled",
    CHATWOOT_WRITE_ENABLED="false",
    LIVE_SOP_ENABLED="false",
    DATABASE_URL="sqlite://",
)
if "--keep" in sys.argv:
    root = Path(tempfile.mkdtemp(prefix="harbin-rehearsal-", dir=ROOT))
    print(root)
else:
    tmp = tempfile.TemporaryDirectory()
    root = Path(tmp.name)
if remote:
    for sub in ["backend/app","backend/data/route-packages","data/knowledge/china2go/service-knowledge"]:
        shutil.copytree(ROOT/sub,root/sub,ignore=shutil.ignore_patterns("__pycache__","*.db*",".env*"))
    (root/"data/knowledge/china2go/route-packages").mkdir()
    sys.path.insert(0,str(ROOT/"backend"))
else:
    shutil.copytree(ROOT/"backend",root/"backend",ignore=shutil.ignore_patterns("__pycache__","*.db*",".env*"))
    shutil.copytree(ROOT/"data",root/"data")
backend = root / "backend"
sys.path.insert(0, str(backend))
import atexit

os.chdir(ROOT/"backend" if remote else backend)
atexit.register(os.chdir, P)
import subprocess

subprocess.run(["git", "apply", "--unidiff-zero", str(P / "service.patch")], cwd=root, check=True)
assert (backend/"app/reception_v3/service.py").read_text("utf8")== (P/"payload/backend/app/reception_v3/service.py").read_text("utf8")
shutil.copy(P / "harbin_policy.py", backend / "app/reception_v3")
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from app.main import app
from app.db import Base
from app.models import Tenant, User, KnowledgeVersion, InboxBinding
from app import route_packages as rp
from app.reception_v3 import skills, runtime, service
from app.reception_config import ReceptionConfiguration
from app.material_library import candidate_materials
from scripts.stage_tibet_routes_20261014 import install_materials
from app.automation_models import AutomationSession
from app.delivery_status import pause_failed_delivery

engine = create_engine(
    "sqlite:///" + (root / "rehearsal.db").as_posix()
    if "--keep" in sys.argv
    else "sqlite://"
)
Base.metadata.create_all(engine)
db = Session(engine)
config = ReceptionConfiguration.model_validate_json(cfg).model_dump()
from app.reception_config import save_setting, SETTING_KEY

save_setting(db, SETTING_KEY, config)
db.flush()
base = skills.compile_skills(db)
assert len(base["routes"]) == 9 and R not in base["routes"]
candidate = json.loads((P / "route-package.json").read_text("utf8"))
rp.install_route_package(candidate)
rp.reload_route_packages()
sd = skills.SKILL_ROOT / R.replace("_", "-")
sd.mkdir()
shutil.copy(P / "SKILL.md", sd)
config["routing"]["enabled_route_variants"].append(R)
save_setting(
    db, SETTING_KEY, ReceptionConfiguration.model_validate(config).model_dump()
)
db.flush()
db.add(Tenant(id=1, name="isolated"))
db.add(
    User(
        id=1,
        email="test@example.invalid",
        display_name="test",
        password_hash="unused",
        role="super_admin",
    )
)
db.add(
    KnowledgeVersion(
        id=1,
        tenant_id=1,
        version_key=candidate["knowledge_version"],
        title="test",
        content_hash="test",
        source_summary={},
    )
)
db.flush()
db.add(InboxBinding(id=1, tenant_id=1, chatwoot_inbox_id=-1, name="isolated"))
db.flush()
manifest = json.loads((P / "asset-manifest.json").read_text("utf8"))
files = {
    a["asset_key"]: (P / "media" / (a["sha256"] + ".jpg")).read_bytes()
    for a in manifest
}
assert all(
    hashlib.sha256(files[a["asset_key"]]).hexdigest() == a["sha256"] for a in manifest
)
for _ in range(2):
    install_materials(
        db, [a for a in manifest if a["available"]], files, root / "media", 1, 1, 1
    )
bundle = skills.compile_skills(db)
materials = candidate_materials(db, 1)
assert len(materials) == 61, len(materials)
assert len(bundle["routes"]) == 10
assert all(v == bundle["routes"][k] for k, v in base["routes"].items())
registry = skills.SkillRegistry(bundle, materials)
assert all(registry.route_skill(r) for r in bundle["routes"])
assert "天池" in str(registry.load(registry.route_skill(R)))
now = "2026-12-13T04:00:00+00:00"


def fresh(**profile):
    return AutomationSession(
        id=-90,
        owner_id=1,
        inbox_binding_id=1,
        environment="playground",
        engine_version="v3",
        mode="journey",
        generation=1,
        messages=[],
        memory=profile,
        controls={
            "route_variant": R,
            "v3": {"opening_started": True},
            "simulation": {"status": "running", "last_wall_at": now},
        },
        virtual_now=now,
    )


def apply(row, event="customer_message", **kw):
    ctx = dict(
        route_variant=row.controls["route_variant"],
        profile=row.memory,
        skills=bundle,
        messages=row.messages,
        now=now,
        state=service.state(row),
        available_materials=materials,
        event=event,
    )
    run = SimpleNamespace(id=-1, input_snapshot=ctx, trace={"logs": []})
    decision = runtime.Decision(
        route_variant=R, route_choice="selected", **kw
    ).model_dump()
    service.apply_decision(db, row, run, bundle, decision)


row = fresh()
apply(row, start_introduction=True)
print(
    [
        (m.get("content_type"), m.get("asset_key"), str(m.get("content"))[:80])
        for m in row.messages
    ]
)
assert (
    len(row.messages) == 2
    and row.messages[0]["content_type"] == "text"
    and row.messages[1]["asset_key"] == R + "_hb_67"
)
from app.reception_v3.route_understanding import task
from app.reception_v3.harbin_policy import review
from app.reception_v3.route_followup import policy_for

for n in range(2, 15):
    v = 57 if n <= 3 else 58 if n <= 5 else 56 if n == 6 else 55 if n <= 8 else 54
    r = fresh(party_size=n)
    g = candidate["content_groups"]["vehicle_" + str(v)]
    apply(r, messages=[dict(text=g["approved_text"], asset_keys=g["asset_keys"])])
    assert len(r.messages) == 2 and r.messages[-1]["asset_key"] == R + "_hb_" + str(
        v
    ), r.messages
print("vehicles OK")
for msg in [
    dict(text="團費為12,780元"),
    dict(text="每人八千元"),
    dict(text="NT$ 8000"),
    dict(script_id="price"),
    dict(is_trip_quote=True, text="起價待定"),
    dict(quote_options=["other"]),
]:
    r = fresh()
    apply(r, messages=[msg])
    assert (
        r.controls["human"]
        and not r.messages
        and "核價" in service.state(r)["handoff_reason"]
    )
for profile in [dict(contact_capture_declined=True), dict(contact_status="provided")]:
    r = fresh(**profile)
    apply(r, messages=[dict(text="方便加LINE嗎？", purpose="contact_invitation")])
    assert r.controls["human"] and not r.messages
r = fresh()
apply(r, messages=[dict(text="團費依出發日期、人數和車型核算，我可以幫您請顧問確認。")])
assert len(r.messages) == 1
from app.reception_v3 import harbin_policy

with patch.object(harbin_policy, "TW_INBOX_IDS", frozenset({-1})):
    for route in ["", R, *base["routes"]]:
        for text in ["J旅", "我是J旅粉絲，想看哈爾濱", "Ｊ 旅，雪鄉", "Just Travel", "從J旅來的"]:
            r = fresh()
            r.controls["route_variant"] = route
            service.add_message(db, r, text, "in")
            apply(r, start_introduction=True)
            assert r.controls.get("human") and len(r.messages) == 1, (route, text)
            assert r.controls["route_variant"] == route
            assert "J旅" in service.state(r)["handoff_reason"]
            service.add_message(db, r, "還在嗎", "after")
            assert not service.state(r).get("pending_event")
    for text in ["不是J旅，想去吉林", "J旅不是我的來源", "Jaguar", "J旅行箱", "滑雪", "哈爾濱"]:
        r = fresh()
        service.add_message(db, r, text, "in")
        apply(r, messages=[dict(text="您想去哪裡呢？")])
        assert not r.controls.get("human"), text
for ids in [frozenset(), frozenset({-2})]:
    with patch.object(harbin_policy, "TW_INBOX_IDS", ids):
        r = fresh()
        service.add_message(db, r, "J旅", "in")
        d = runtime.Decision().model_dump()
        assert harbin_policy.source_review(db, r, "customer_message", d) == d
print("handoff OK")
for text in [
    "哈爾濱",
    "哈尔滨",
    "Harbin",
    "哈爾冰",
    "想去雪鄉",
    "朋友說東北可以玩雪",
    "不是J旅，想去吉林",
    "只想看天池",
    "還不確定",
    "滑雪",
    "Harbin for two?",
]:
    r = fresh()
    r.controls = {**r.controls, "route_variant": "peach_11d_2027"}
    service.add_message(db, r, text, "event")
    service.add_message(db, r, text, "event")
    assert len(r.messages) == 1
    payload = task(
        dict(
            messages=r.messages,
            skills=bundle,
            route_variant="peach_11d_2027",
            profile={},
            now=now,
        )
    )
    assert payload["current_customer_messages"][0]["text"] == text
    assert payload["selected_route_before_turn"] == "peach_11d_2027"
    assert any(a["id"] == R and "J旅" in a["guidance"] for a in payload["routes"])
print("input OK")
service.complete_delivery(row, row.messages[0]["id"], "simulated_delivered")
service.add_message(db, row, "改成三月呢？", "change")
assert service.state(row)["pending_event"] == "customer_message"
r = fresh()
r.messages = [
    dict(
        id="pending",
        direction="outgoing",
        status="draft",
        proactive=True,
        plan_id="old",
    )
]
service.add_message(db, r, "幾天？", "reply")
assert r.messages[0]["status"] == "cancelled"
assert policy_for(bundle, R, {})["checkpoints"] == {"daily_wait": 1440}
with patch("app.reception_v3.live.cancel") as cancel, patch(
    "app.operations.ensure_handoff"
) as handoff:
    pause_failed_delivery(
        SimpleNamespace(get=lambda *a: SimpleNamespace(id=1)),
        SimpleNamespace(
            conversation_state_id=1, content_attributes={"external_error": "附件超时"}
        ),
    )
    cancel.assert_called_once()
    handoff.assert_called_once()
    assert "附件" in handoff.call_args.args[-1]
os.chdir(P)
assert set(files) - {m["key"] for m in materials} == {
    R + "_hb_" + n for n in ["44", "62", "63"]
}
assert all(
    set(g["asset_keys"]) <= {m["key"] for m in materials}
    for g in candidate["content_groups"].values()
)
assert not bundle["routes"][R]["scripts"]
assert all(
    k in bundle["routes"][R]["aliases"]
    for k in ["哈尔滨", "哈爾濱", "哈尔冰", "Harbin", "Snow Town"]
)
r = fresh()
apply(r, start_introduction=True)
for m in list(r.messages):
    service.complete_delivery(r, m["id"], "simulated_delivered")
assert not service.parts_for(
    db,
    r,
    bundle,
    runtime.Decision(route_variant=R, start_introduction=True).model_dump(),
)[1]
apply(r, messages=[dict(text="第一天在哈爾濱接站。", asset_keys=[R + "_hb_67"])])
assert sum(m.get("asset_key") == R + "_hb_67" for m in r.messages) == 1
for route in base["routes"]:
    dec = runtime.Decision(
        route_variant=route, messages=[dict(text="團費12,780元", is_trip_quote=True)]
    ).model_dump()
    assert review(dec, fresh(), "customer_message") == dec
for msg in [
    "1/3至1/28為平季",
    "9～14位參考14座中巴",
    "12月上旬園區可能未開",
    "2027年2月6日為旺季",
    "2位就能出發",
    "天池視天氣開放。",
]:
    r = fresh()
    apply(r, messages=[dict(text=msg)], followup_checkpoint="daily_wait")
    assert len(r.messages) == 1 and not r.controls.get("human")
for profile in [dict(contact_capture_declined=True), dict(contact_status="provided")]:
    r = fresh(**profile)
    apply(r, messages=[dict(text="行程有安排松花湖滑雪。")], followup_checkpoint="daily_wait")
    assert len(r.messages) == 1 and not service.state(r).get("next_check_minutes")
for event in ("interaction_due", "silence_due"):
    for profile, text in [
        ({"contact_capture_declined": True}, "您想幾月去？"),
        ({}, "團費12980"),
    ]:
        r = fresh(**profile)
        apply(r, event=event, messages=[dict(text=text)])
        assert (
            not r.messages
            and service.state(r)["last_reason"] == "harbin_followup_suppressed"
        )
        assert not r.due_at
r = fresh()
r.controls["v3"]["opening_started"] = False
service.add_message(db, r, "想了解哈爾濱9日", "first")
assert len(r.messages) == 1
apply(r, start_introduction=True)
assert [m["content_type"] for m in r.messages] == ["text", "text", "image"], [
    m["content_type"] for m in r.messages
]
import copy
for inbox in [150774, 150781, 128859, 128853, 142196, 152413, 152400, 151638, -99]:
    r=fresh()
    r.environment="live"
    scoped=harbin_policy.scope(SimpleNamespace(get=lambda *args:SimpleNamespace(chatwoot_inbox_id=inbox)),r,copy.deepcopy(bundle))
    assert (R in scoped["routes"]) == (inbox in [128853,142196,152413,152400,151638])
    if inbox==150774:
        assert scoped["routes"]==base["routes"]
for n in [1,15,22]:
    r=fresh()
    apply(r,profile={"party_size":n},start_introduction=True)
    assert r.controls["human"] and not r.messages
if remote:
    for route, question in [
        ("","我想看哈尔滨雪乡9日的行程"),
        ("","哈爾冰想去看雪，兩位多少錢？"),
        (R,"不是J旅，我們4位，雪鄉住哪裡？不想留電話"),
        (R,"改成7月去可以看冰雪大世界嗎？"),
        (R,"天池一定看得到嗎？"),
        (R,"我們15人想包車"),
        ("peach_11d_2027","西藏那邊能滑雪嗎？")]:
        r=fresh()
        r.controls["route_variant"]=route
        service.add_message(db,r,question,"in")
        ctx=dict(route_variant=route,profile={},skills=bundle,messages=r.messages,buffered_questions=r.messages,now=now,state=service.state(r),available_materials=materials,event="customer_message")
        dec,logs,_=runtime.run_agent(copy.deepcopy(ctx))
        run=SimpleNamespace(id=-98,input_snapshot=ctx,trace={"logs":logs})
        service.apply_decision(db,r,run,bundle,dec)
        if "15人" in question:
            assert r.controls.get("human"), dec.get("profile")
        if "西藏" in question:
            assert r.controls["route_variant"]!=R
        if "9日的" in question:
            assert any(m.get("asset_key")==R+"_hb_67" for m in r.messages)
        print(json.dumps([question,dec["route_variant"],service.state(r).get("handoff_reason"),[m.get("asset_key") or m.get("content") for m in r.messages[1:]]],ensure_ascii=False),flush=True)
db.commit()
db.close()
engine.dispose()
print(
    "PASS: registry, route isolation, introduction, map deduplication, contact and price guards, cancellation"
)
