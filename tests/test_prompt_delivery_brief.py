from datetime import timedelta
from jshi.voice.dialogue import delivery_brief
from jshi.tool.service import select_tool_related_entries
from jshi.tool.contract import utc_now


def test_delivery_projects_facts_without_transport_ids():
    text = delivery_brief({'reply_id':'long-secret','targets':[['OBJ-1']]*4,
        'played_text':'已经说完。','partial_text':'正在说的句子。','pending_text':'尚未说。',
        'reason':'connection closed'})
    assert 'OBJ-' not in text and 'long-secret' not in text
    assert '已播｜匠石：已经说完。' in text
    assert '部分播放（具体进度未知）' in text and '未播｜' in text


def test_old_unrelated_open_work_is_not_repeated_but_related_work_can_return():
    now = utc_now()
    item = {'section':'recent','work_open':True,'updated_at':now-timedelta(days=14),
        'used_at':now-timedelta(days=14),'need':'banana milk supermarket','tool_name':'search'}
    assert not select_tool_related_entries([item], query='geometry algebra homework',now=now,ttl_s=1)
    assert select_tool_related_entries([item],query='banana milk supermarket',now=now,ttl_s=1)


def test_waiting_intake_is_not_a_perpetually_executing_job():
    now = utc_now()
    stamp = now - timedelta(days=40)
    item = {'section': 'in_use', 'status': '待补信息', 'need': '打开 deep sea 网页版',
            'used_at': stamp, 'updated_at': stamp, 'waiting_for': ['要查什么？']}
    def selected(query, **changes):
        return select_tool_related_entries([{**item, **changes}], query=query, now=now, ttl_s=1)
    assert not selected('你想知道我家在哪里吗？')
    assert not selected('这里的景色怎么样？')
    assert selected('上次那个任务还缺什么？')
    assert selected('打开 deep sea 网页版')
    assert selected('我家在杭州。', updated_at=now)
    assert selected('我家在杭州。', status='使用中')
