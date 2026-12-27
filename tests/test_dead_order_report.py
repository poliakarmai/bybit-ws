import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / 'scripts' / 'dead_order_report.py'


def _load_module():
    spec = importlib.util.spec_from_file_location('dead_order_report', SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_flag_order_older_than_ttl():
    d = _load_module()
    now = 1_800_000_000.0
    order = {'symbol': 'NEARUSDT', 'orderLinkId': 'ae_near_1',
             'createdTime': str(int((now - 10 * 3600) * 1000))}
    result = d.classify_order(order, now=now)
    assert result['ttl_expired'] is True
    assert 'older than TTL' in str(result.get('reason', ''))
    order2 = {'symbol': 'GRAMUSDT', 'orderLinkId': 'ae_gram_1',
              'createdTime': str(int((now - 600) * 1000))}
    assert d.classify_order(order2, now=now)['ttl_expired'] is False


def test_classify_deviation_band():
    d = _load_module()
    order = {'symbol': 'GRAMUSDT', 'price': '0.699', 'orderLinkId': 'ae_gram_1'}
    r = d.classify_deviation(order, market_price=0.721)
    assert r['deviation_pct'] == -3.05
    assert r['band'] == '3–10%'
    r1 = d.classify_deviation({'symbol': 'XLMUSDT', 'price': '0.113', 'orderLinkId': 'ae_xlm_1'}, market_price=0.1149)
    assert r1['band'] == '<3%'
    r2 = d.classify_deviation(order, market_price=0.75)
    assert r2['band'] == '3–10%'
    r3 = d.classify_deviation(order, market_price=1.00)
    assert r3['band'] == '>10%'


def test_flag_repeatedly_reposted_at_same_price():
    d = _load_module()
    now = 1_800_000_000.0
    orders = [
        {'symbol': 'GRAMUSDT', 'price': '0.699', 'orderLinkId': 'ae_gram_1',
         'createdTime': str(int((now - 8 * 3600) * 1000))},
        {'symbol': 'GRAMUSDT', 'price': '0.699', 'orderLinkId': 'ae_gram_2',
         'createdTime': str(int((now - 5 * 3600) * 1000))},
        {'symbol': 'GRAMUSDT', 'price': '0.699', 'orderLinkId': 'ae_gram_3',
         'createdTime': str(int((now - 2 * 3600) * 1000))},
        {'symbol': 'AVAXUSDT', 'price': '5.549', 'orderLinkId': 'ae_avax_1',
         'createdTime': str(int((now - 1 * 3600) * 1000))},
    ]
    result = d.detect_repeated_repost(orders)
    assert len(result) == 1
    assert result[0]['symbol'] == 'GRAMUSDT'
    assert result[0]['repost_count'] == 3


def test_build_report_includes_live_and_history():
    d = _load_module()
    now = 1_800_000_000.0
    live = [
        {'symbol': 'GRAMUSDT', 'price': '0.699', 'orderLinkId': 'ae_gram_1',
         'qty': '71.4', 'createdTime': str(int((now - 600) * 1000))},
        {'symbol': 'AVAXUSDT', 'price': '5.549', 'orderLinkId': 'ae_avax_1',
         'qty': '9', 'createdTime': str(int((now - 2 * 3600) * 1000))},
    ]
    market_prices = {'GRAMUSDT': 0.721, 'AVAXUSDT': 5.726}
    historical_fills = {
        'GRAMUSDT': [
            {'price': 0.698, 'orderLinkId': 'ae_gram_0', 'ts': now - 12 * 3600},
        ],
    }
    report = d.build_report(live, market_prices, historical_fills, now=now)
    assert len(report['live_orders']) == 2
    assert report['summary']['by_band'].get('<3%', 0) == 0
    assert report['summary']['by_band'].get('3–10%', 0) == 2
    assert 'GRAMUSDT' in str(report['repeated_reposts'] or report['live_orders'])