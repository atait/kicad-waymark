"""query (Part C): what copper and pads are where, read-only."""
from test_server import call
from test_edit import LED_A


def test_query_near_a_point_lists_items_nearest_first_with_pin_functions(server):
    env, _ = call(server, 'query', near={'x': 120.475, 'y': 109.365, 'radius': 1})
    items = env['items']
    assert items[0]['ref'] == 'U1.7' and items[0]['distance'] == 0 and items[0]['function'] == 'DISCH_7'
    assert items[0]['number'] == '7' and items[0]['net'] == '/DIS' and items[0]['size'] == [1.95, 0.6]
    assert [i['distance'] for i in items if 'distance' in i] == sorted(i['distance'] for i in items if 'distance' in i)
    assert all(i['distance'] <= 1 for i in items if 'distance' in i)
    track = next(i for i in items if i['kind'] == 'track')
    assert track['uuid'] and track['layer'] == 'B.Cu' and {'x1', 'y1', 'x2', 'y2', 'width'} <= set(track)


def test_query_a_part_gives_its_pads_in_order_and_the_copper_on_them(server):
    env, _ = call(server, 'query', part='U1')
    assert env['items'][0]['kind'] == 'footprint' and env['items'][0]['pads'] == 8
    pads = [i for i in env['items'] if i['kind'] == 'pad']
    assert [p['number'] for p in pads] == [str(k) for k in range(1, 9)]
    assert env['counts']['track'] >= 1 and all(i['net'] in {p['net'] for p in pads}
                                               for i in env['items'] if i['kind'] == 'track')
    env, _ = call(server, 'query', part='U99')
    assert env['error']['code'] == 'BAD_INPUT'


def test_query_region_filters_and_route_ids(server):
    env, _ = call(server, 'commit_copper', **LED_A)
    env, _ = call(server, 'query', region={'x1': 114, 'y1': 116, 'x2': 119, 'y2': 119}, nets=['/LED_A'],
                  kinds=['track', 'via'])
    assert env['counts'] == {'track': 5, 'via': 2} and all(i['route'] == 'r1' for i in env['items'])
    env, _ = call(server, 'query', region={'x1': 114, 'y1': 116, 'x2': 119, 'y2': 119}, layers=['B.Cu'],
                  kinds=['track'])
    assert env['counts'] == {'track': 1}
    env, _ = call(server, 'query', near={'x': 0, 'y': 0}, part='U1')
    assert env['error']['code'] == 'BAD_INPUT'
    env, _ = call(server, 'query', region={'x1': 100, 'y1': 100, 'x2': 140, 'y2': 130}, limit=3)
    assert len(env['items']) == 3 and env['truncated'] and 'limit' in env['summary']
