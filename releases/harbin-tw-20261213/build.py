"""Rebuild a local candidate from the three reviewed inputs. No network."""
import hashlib, io, json, re, sys, zipfile
from pathlib import Path
from bs4 import BeautifulSoup
from PIL import Image

OUT = Path(__file__).resolve().parent
R = "harbin_tw_9d"
html, source, archive = map(Path, sys.argv[1:])
lines = [""] + source.read_text("utf8").splitlines()
body = BeautifulSoup(html.read_bytes(), "html.parser").get_text(" ", strip=True)
flat = lambda s: "".join(s.split())
page_text = flat(body)
assert all(flat(s) in page_text for s in lines[20:810] if s.strip())
digest = lambda data: hashlib.sha256(data).hexdigest()


def save(name, obj):
    (OUT / name).write_text(
        json.dumps(obj, ensure_ascii=False, indent=2) + "\n", "utf8"
    )


def key(num):
    return f"{R}_hb_{num:02d}"


facts, groups, assets = [], {}, []


def group(name, text, ref, images=()):
    fid = R + "." + name
    facts.append(dict(id=fid, text=text, source_ref="TW1.0:L" + ref))
    groups[name] = dict(
        approved_text=text,
        evidence_refs=[fid],
        asset_keys=[key(i) for i in images],
        initial_delivery=name == "intro",
        delivery_mode="text_then_assets" if images else "text_only",
    )


group(
    "intro",
    "這趟東北9日從哈爾濱玩到吉林，會逛冰雪大世界、住雪鄉農家小院，還會去長白山和松花湖滑雪。2位就能包一台車，由普通話司機兼嚮導帶你們玩，全程不進購物店～",
    "20-42,75-78",
    [67],
)
days = [
    "哈爾濱接機或接站，入住後自由活動，可以逛中央大街。",
    "紅專街早市、索菲亞大教堂、中央大街、冰雪大世界，依開園情況安排。",
    "到雪鄉坐馬拉爬犁、看雪蘑菇夜景，住有獨立衛浴的農家炕房。",
    "雪地摩托、雪地越野車、橫道河子，住牡丹江。",
    "鏡泊湖冰瀑與冬捕視天氣及開放情況而定，傍晚到延吉。",
    "海蘭台、餵馴鹿、冰封玫瑰、恩都裡，住二道白河溫泉酒店。",
    "長白山天池視天氣開放，另有長白瀑布、聚龍溫泉、地下森林、小孔冰釣2小時。",
    "雪地漂流、松花湖滑雪3小時，再到吉林。霧凇要看天氣。",
    "吉林霧凇長廊，能否看到霧凇要看天氣。長春或哈爾濱送機或送站，訂回程前先確認散團點。",
]
refs = [i for i in range(88, 129) if lines[i].startswith("「")]
assert len(refs) == 9
for n, (start, end, summary) in enumerate(zip(refs, refs[1:] + [129], days), 1):
    ids = [int(s[2:4]) for s in lines[start:end] if s.startswith("HB")]
    group(f"day_{n}", f"第{n}天，" + summary, f"{start-1}-{end-1}", ids)
for lo, hi, num in [(2, 3, 57), (4, 5, 58), (6, 6, 56), (7, 8, 55), (9, 14, 54)]:
    i = lines.index("HB" + str(num), 185, 207)
    group(
        "vehicle_" + str(num),
        lines[i - 2] + "參考" + lines[i - 1] + "，需核實行李與可載人數，車型與司機不指定。",
        str(i - 2) + "-" + str(i),
        [num],
    )
group(
    "lodging",
    "市區四鑽酒店，例如哈爾濱伯爵公館或同級。雪鄉一家一間炕，有獨立衛浴。二道白河參考雲水瀾庭或同級，依實際安排。",
    "225-232,281-302",
    [39, 38],
)
group(
    "cost",
    "含酒店早餐，午晚餐自理，報名時先告知飲食需求。含馬拉爬犁、雪地摩托、雪地越野車、滑雪的雪鞋雪板雪杖及雪圈；滑雪服、手套、雪鏡不含，教練、租借和小費先核實。",
    "230-271,413",
)
group(
    "season",
    "2026年12月中下旬至2027年1/2、1/29至2/12旺季交顧問核房；1/3至1/28及2/13至2/28為平季。12月上旬園區可能未開，建議延後。3月至11月想賞雪可改冬季，想看風景交顧問另排，勿承諾雪況。",
    "147-182",
)
group("extra", "東北虎林園、太陽島雪博會、伏爾加莊園、霧凇島、查干湖、亞布力、漠河不在標準路線。麓角村冰掛未確認。若想加點請顧問核實。", "497-530")
group("service", "普通話司機兼嚮導，另有群組行程管家協助訂餐廳、安排旅拍。兒童和長輩依年齡與活動能力核對玩法。", "234-242,255-263")
for i, (msg, nums) in enumerate(
    [
        ("您想哪個月去看冰雪大世界呢？", [1]),
        ("馬拉爬犁和雪地摩托都含在行程裡，您比較想試哪一個呢？", []),
        ("司機兼嚮導也能推薦當地美食，您想試試東北菜嗎？", []),
        ("雪鄉農家小院有獨立衛浴，您想體驗東北炕房嗎？", [38]),
        ("松花湖有適合初學者的緩坡，您之前滑過雪嗎？", [34]),
        ("您大概什麼時候比較能確定假期呢？", []),
    ],
    1,
):
    groups["follow_" + str(i)] = dict(
        approved_text=msg,
        asset_keys=list(map(key, nums)),
        delivery_mode="text_then_assets" if nums else "text_only",
        initial_delivery=False,
        evidence_refs=["service.requirements"],
    )
index = {
    int(lines[i][2:]): lines[i + 1]
    for i in range(560, 809)
    if re.fullmatch("HB[0-9]{2}", lines[i])
}
media = OUT / "media"
media.mkdir(exist_ok=True)
with zipfile.ZipFile(archive) as z:
    for f in sorted(z.namelist()):
        num = int(Path(f).name[2:4])
        if num in (65, 66):
            continue
        raw = z.read(f)
        with Image.open(io.BytesIO(raw)) as img:
            assert img.format == "JPEG"
            img.verify()
        if num == 67:
            assert raw == (source.parent / "HB67.jpg").read_bytes()
        sha = digest(raw)
        (media / (sha + ".jpg")).write_bytes(raw)
        name = index[num]
        if num in (44, 62, 63):
            bucket = "held"
        else:
            bucket = None
        bucket = bucket or next(
            (g for g, v in groups.items() if key(num) in v["asset_keys"]), None
        )
        if not bucket:
            bucket = "image_" + str(num)
            groups[bucket] = dict(
                approved_text=name,
                asset_keys=[key(num)],
                delivery_mode="assets_only",
                initial_delivery=False,
                evidence_refs=["service.requirements"],
            )
        assets.append(
            dict(
                asset_key=key(num),
                route_variant=R,
                source_archive=archive.name,
                source_filename=f,
                sha256=sha,
                byte_size=len(raw),
                display_name=name,
                content_group_key=bucket,
                content_family="harbin:" + sha,
                what_it_shows=name,
                recommended_caption=name,
                available=num not in (44, 62, 63),
            )
        )
assert {a["asset_key"] for a in assets} == set(
    map(key, set(range(1, 68)) - {36, 65, 66})
)
aliases = "東北 东北 哈爾濱 哈尔滨 哈爾濱9日 哈尔冰 哈爾冰 冰城 雪鄉 雪乡 長白山 长白山 延吉 吉林 長春 长春 牡丹江 鏡泊湖 镜泊湖 二道白河 松花湖 冰雪大世界 Harbin Xuexiang Changbai Changbaishan Yanji Jilin Changchun Mudanjiang Jingpo".split() + [
    "Northeast China",
    "Snow Town",
]
save("asset-manifest.json", assets)
save(
    "route-package.json",
    dict(
        schema_version=1,
        package_version="2026-12-13.harbin-tw-v1",
        knowledge_version="china2go-peach-two-products-20260829-v1",
        route_variant=R,
        branch=R,
        name="哈爾濱・雪鄉・長白山・吉林9日",
        selection_title="哈爾濱雪鄉長白山吉林9日",
        selection_aliases=aliases,
        match_keywords=aliases,
        routing_guidance="依自由對話辨識東北旅行含繁簡、拼錯、空格、英文地名及轉述。滑雪、看雪、天池、同名或否定不足以切線。明確J旅或Just Travel粉絲來源含同問東北，保留來源與方向，直接handoff，不承諾同團、暗號或優惠。否定、僅人名不算。全英文或要求外語服務交人工確認。",
        default_entry_message="想了解哈爾濱9日",
        required_slots=["party_size", "departure_window"],
        initial_delivery_interval_seconds=3,
        opening_text_in_introduction=True,
        intake=dict(
            enabled=False,
            field="party_size",
            question="這次預計幾位同行呢？",
            options=["尚未確定"],
            wait_seconds=30,
        ),
        ai_guidance="只依本版9日資料，過往8日價格及權益不適用。行程活動視天氣及景區營運，不能保證。",
        source={
            k + "_sha256": digest(p.read_bytes())
            for k, p in [("html", html), ("archive", archive), ("text", source)]
        },
        knowledge_facts=facts,
        content_groups=groups,
        content_sequence=["intro"],
        fixed_answers=[],
        followup_policy=dict(
            enabled=True,
            checkpoints={"daily_wait": 1440},
            daily_sequence=["follow_" + str(i) for i in range(1, 7)],
            allow_repeat_invitation=False,
            guidance="只在原渠道允許且客人未回、未拒聯、未留資、未轉人工時評估。第1、2、3、5、7天按序選一個未談過的話題，之後最多收尾一次。客人回話即停止舊追蹤。",
        ),
    ),
)
