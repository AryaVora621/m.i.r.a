from copy import deepcopy
from datetime import datetime, timezone

from feed_context import FeedContext, build_feed_context

NOW = datetime(2026, 12, 19, 12, tzinfo=timezone.utc).timestamp()
STAMP = '2026-12-19T12:00:00Z'


def snapshot(source='calendar'):
    return dict(schema=1, source=source, snapshot_id='synthetic', complete=True,
                updated_at=STAMP, health='fresh', items=[dict(id='event1', version='1', updated_at=STAMP,
                    title='Synthetic event', due_at='2026-12-19T13:00:00Z', status='open', url='https://example.invalid/1')])


def test_freshness_uses_source_time_not_mail_or_fetch_time():
    old = snapshot()
    old['updated_at'] = '2026-12-18T12:00:00Z'
    old['fetched_at'] = STAMP
    old['mail_updated_at'] = STAMP
    result = build_feed_context([old], now=NOW)
    assert 'stale' in result and 'Synthetic event' not in result and '13:00' not in result
    assert 'Synthetic event' in build_feed_context([snapshot()], now=NOW)


def test_future_incomplete_item_stale_and_digest_only():
    future = snapshot()
    future['updated_at'] = '2026-12-19T12:03:00Z'
    assert 'Synthetic event' not in build_feed_context([future], now=NOW)
    incomplete = snapshot()
    incomplete['complete'] = False
    assert 'Synthetic event' not in build_feed_context([incomplete], now=NOW)
    stale_item = snapshot()
    stale_item['items'][0]['updated_at'] = '2026-12-18T12:00:00Z'
    assert 'Synthetic event' not in build_feed_context([stale_item], now=NOW)
    missing_id = snapshot()
    del missing_id['items'][0]['id']
    rendered = build_feed_context([missing_id], now=NOW)
    assert 'digest only' in rendered and 'due_at' not in rendered


def test_guest_budget_and_cache_invalidation():
    feed = FeedContext()
    large = snapshot()
    large['items'] *= 200
    feed.update(large)
    assert len(feed.render(now=NOW)) <= 6000
    assert len(build_feed_context([large], now=NOW, retrieval_max_chars=200)) <= 200
    feed.set_guest(True)
    feed.update(snapshot())
    assert feed.render(now=NOW) == ''
    feed.set_guest(False)
    assert 'Synthetic event' not in feed.render(now=NOW)


def test_owner_waiting_is_not_owner_question():
    data = snapshot('fork')
    data['items'][0]['direction'] = 'owner_to_agent'
    assert 'Synthetic event' not in build_feed_context([data], now=NOW)
