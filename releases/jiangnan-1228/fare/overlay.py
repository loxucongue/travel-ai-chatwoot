"""Build the 1.0 Jiangnan tariff from section 3 of the TW operator's export.

Only the customer-facing adult bands are published. The source doesn't
specify a valid year or holiday calendar. Never infer one at build time.
"""
import json
from pathlib import Path
import shutil

HERE = Path(__file__).resolve().parent
ROUTE = 'jiangnan_micro_5d'
BANDS = ((2, 3, 6680), (4, 5, 6480), (6, 7, 6280))
SOURCE = 'China2Go_AI對話流程_上海蘇杭烏鎮5天_台灣版.html#3'


def add_prices(pkg: dict) -> None:
    if pkg.get('route_variant') != ROUTE:
        raise ValueError('jiangnan_tariff_wrong_route')
    scripts = pkg.setdefault('fixed_answers', [])
    if any(row['id'].startswith('price_') for row in scripts):
        raise ValueError('jiangnan_tariff_already_configured')
    pkg['knowledge_facts'].append(dict(
        id=ROUTE + '.room_difference', source_ref=SOURCE,
        text='只在客人詢問單人房或房差時說明，標準團單人房差參考人民幣1,100元，房況需確認。'
             '單人包團費用不能用雙人價加房差推算，需獨立核實。',
    ))
    for low, high, cny in BANDS:
        key = f'price_{low}_{high}'
        if key in pkg['content_groups']:
            raise ValueError('jiangnan_tariff_group_conflict')
        fid = ROUTE + '.' + key
        text = (
            '【上海蘇杭＋烏鎮5天微包團】\n'
            f'{low}～{high}位成人，非假期參考價：人民幣¥{cny:,}／人（2人一間）。\n'
            '春節、五一及十一長假另計，實際費用依出發日期確認。\n\n'
            '包含：持證導遊兼司機、專屬座車、上海機場接送、4晚四鑽酒店（含烏鎮西柵景區內1晚）'
            '及早餐、行程門票與預約、觀光車、西湖遊船、杭州足浴、上海地鐵一日卡、'
            '旅行社責任險、車輛座位險、旅遊意外險、每人每天1瓶水及行程小管家代訂服務。\n\n'
            '不含：機票、台胞證、午晚餐、小費（導遊兼司機建議每人每天人民幣30元）及個人消費。'
        )
        pkg['knowledge_facts'].append(dict(id=fid, text=text, source_ref=SOURCE))
        pkg['content_groups'][key] = dict(
            approved_text=text, asset_keys=[], evidence_refs=[fid], initial_delivery=False,
            delivery_mode='text_then_assets', purpose=key,
        )
        scripts.append(dict(
            id=key, name=f'{low}～{high}位成人非假期參考價', status='active',
            answer_text=text, source_ref=SOURCE, content_group_key=key, topics=['price'],
            fact_ids=[fid], asset_ids=[], party_size_min=low, party_size_max=high,
            positive_examples=[f'{low}人江南5天微包團費用'],
            negative_examples=['人數未確定', '含兒童', '春節、五一、十一', '另行訂製'],
            usage_note='僅本線標準5日非假期成人每人參考價。僅選實際人數一檔，script_id引用，'
                       'text留空。報價不代表日期確認或已訂妥。房差只在問到單房時單獨說明。',
        ))


def apply(backend: Path) -> None:
    backend = Path(backend)
    package = backend / 'data' / 'route-packages' / ROUTE / 'route-package.json'
    pkg = json.loads(package.read_bytes())
    add_prices(pkg)
    reception = backend / 'app/reception_v3'
    runtime = reception / 'runtime.py'
    src = runtime.read_bytes()
    anchor = b'                if not interaction_task:\n                    fare_error = consultation.fare_contract('
    if src.count(anchor) != 1 or b'from app.reception_v3.jiangnan_fares import' in src:
        raise ValueError('jiangnan_tariff_unexpected_runtime')
    hook = b"""                if 'jiangnan_micro_5d' in context['skills']['routes']:
                    from app.reception_v3.jiangnan_fares import offer_error
                    fare_issue = offer_error(context, decision)
                    if fare_issue:
                        repair_hint = fare_issue
                        if not interaction_task and context.get('event') in ('customer_message', 'introduction_completed'):
                            log['fare_issue'] = fare_issue
                        raise ValueError(fare_issue)
"""
    src = src.replace(anchor, hook + anchor)
    compile(src, str(runtime), 'exec')
    runtime.write_bytes(src)
    shutil.copyfile(HERE / 'jiangnan_fares.py', reception / 'jiangnan_fares.py')
    package.write_bytes((json.dumps(pkg, ensure_ascii=False, indent=2) + '\n').encode('utf-8'))
