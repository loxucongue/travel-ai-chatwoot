"""Offline review of the unpublished AU regular fares. No imports from a worker or channel."""
from datetime import date, timedelta
from pathlib import Path
import json


def contains(day, bounds):
    low, high = bounds
    return low <= day <= high if low <= high else day >= low or day <= high


def match(table, route, day):
    product = table['products'][route]
    special = [b for b in product['bands'] if b.get('departure') == day.isoformat()]
    if special:
        [item] = special
        return item
    md = day.strftime('%m-%d')
    if day.weekday() != product['weekday'] or any(contains(md, r) for r in table['conditions']['exclude']):
        return None
    items = [b for b in product['bands'] if any(contains(md, r) for r in b.get('ranges', []))]
    if len(items) > 1:
        raise ValueError('ambiguous_rate')
    return items[0] if items else None


def preview(table, route, day, private_size=None):
    if table['status'] != 'pending_confirmation' or table['effective_from'] or table['effective_to']:
        raise ValueError('use_only_for_unpublished_simulation')
    item = match(table, route, day)
    if not item:
        return None
    price = item['price_cny']
    if private_size is not None:
        rule = table['conditions']['private'].get(str(private_size))
        if not rule or 'departure' in item:
            return None
        if 'percent' in rule:
            price, remainder = divmod(price * rule['percent'], 100)
            if remainder:
                raise ValueError('rounding_not_reviewed')
        else:
            price += rule['add']
    return dict(internal_only=True, cny_per_person=price, single_room_extra=item['supplement_cny'])


def audit(root):
    table = json.loads((root/'au-regular-rates-20261228.json').read_bytes())
    assets = json.loads((root/'au-regular-maps-20261228.json').read_bytes())
    products = json.loads((root/'market-candidates-20261226.json').read_bytes())['products']
    a, l = 'tibet_overview_10d', 'tibet_linzhi_8d'
    b, w = 'tibet_essence_8d', 'tibet_winter_8d'
    assert set(table['products']) == {a, l, b, w}
    assert table['market'] == 'au_page' and table['currency'] == 'CNY'
    assert not assets['automatic_delivery']
    by_id = {item['number']: item for item in assets['items']}
    assert len(by_id) == len(assets['items']) == 73
    assert by_id['19']['sha256'] == by_id['51']['sha256']
    assert by_id['19']['review'] == 'mislabelled_do_not_use'
    assert products[b]['regular_service']['map_index'] is None
    checked, coverage = 0, set()
    for route, item in table['products'].items():
        product = products[route]
        assert product['regular_service']['regular_weekday'] == item['weekday']
        assert not product.get('fare_scope') and not product.get('price_revision')
        assert product['regular_service']['fare_status'] == 'pending_confirmation'
        if mid := product['regular_service']['map_index']:
            assert route == by_id[mid]['route']
            assert any(photo.get('sha256') == by_id[mid]['sha256'] and not photo['verified_for_delivery']
                       for photo in product.get('photos', {}).values())
        for i in range(365):
            day = date(2027, 1, 1) + timedelta(days=i)
            band = match(table, route, day)
            shared = preview(table, route, day)
            checked += 1
            if band:
                coverage.add((route, item['bands'].index(band)))
                assert shared['cny_per_person'] == band['price_cny']
                assert shared['single_room_extra'] == band['supplement_cny']
                assert not shared.get('approved') and shared['internal_only']
            else:
                assert shared is None
            for count in (1, 2, 3, 4, 5, 6, 7):
                value = preview(table, route, day, count)
                checked += 1
                if not band or 'departure' in band or count not in (2, 3, 4, 6):
                    assert value is None
                else:
                    unit = band['price_cny']
                    assert value['cny_per_person'] == {2: unit * 155 // 100, 3: unit * 12 // 10,
                                                       4: unit + 400, 6: unit}[count]
    assert len(coverage) == 16
    assert match(table, a, date(2027, 3, 30)) is None and match(table, l, date(2027, 3, 30)) is None
    assert match(table, b, date(2027, 4, 1))['price_cny'] == 9480
    for route, when, amount in ((w, 5, 10980), (b, 6, 11480), (a, 10, 12980)):
        assert preview(table, route, date(2027, 2, when)) == dict(
            internal_only=True, cny_per_person=amount, single_room_extra=None)
        assert not match(table, route, date(2028, 2, when))
    assert not match(table, l, date(2027, 2, 10))
    assert not match(table, a, date(2027, 10, 12))
    return dict(scope='internal_only', assignments=checked, bands=len(coverage), images=len(by_id),
                distinct=len({x['sha256'] for x in by_id.values()}), repriced_live_products=0)


if __name__ == '__main__':
    import sys
    assert __debug__
    root = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parents[1]/'data/knowledge/china2go'
    print(json.dumps(audit(root), sort_keys=True))
