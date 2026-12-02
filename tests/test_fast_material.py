from jshi.fast.material import shared_material


def test_shared_fields_keep_host_codes_and_short_reply_permission():
    view = {'scene':'二人刚进门', 'version':3, 'generation':2, 'archived_unread_count':1, 'events':['旧话']}
    for permission in ({'allowed':False}, {'allowed':False, 'person_code':'P2'}):
        assert shared_material(view, {'P1':'a', 'P2':'b'}, {'a':'小林'}, short_chat=permission, now=123) == {
            'jev_scene':'二人刚进门', 'jev_material_scope':{'version':3, 'generation':2, 'archived_unread_count':1},
            'people':{'P1':'小林', 'P2':'P2'}, 'short_chat':permission, 'now':123,
        }


def test_old_scene_deictic_time_is_marked_in_input():
    view = {'scene':'约18秒前有人开口', 'scene_written_at':21_000, 'version':3,
            'generation':2, 'archived_unread_count':0}
    material = shared_material(view, {}, {}, short_chat={}, now=80_300)
    assert '59.3秒前' in material['jev_scene'] and '约18秒前有人开口' in material['jev_scene']
    assert view['scene'] == '约18秒前有人开口'


def test_settle_keep_background_respects_each_voice_entry():
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import Mock
    from jshi.app.voice_judge import VoiceJudgmentMixin

    async def run():
        for origin in ('typed', 'speech', 'deferred'):
            calls = []
            host = Mock()
            async def publish(*args):
                calls.append('publish')
            host._publish_attribution = publish
            host._capture_jev_inputs.side_effect = lambda *a, **kw: calls.append('capture')
            host._update_jev_continuation.side_effect = lambda *a: calls.append('continuation')
            host._preserve_background.side_effect = lambda *a: calls.append('background')
            decision = SimpleNamespace(action='ignore')
            result = await VoiceJudgmentMixin._settle_judgment(host, (), decision,
                                                              {'control':'keep','route':'background'}, (), origin=origin)
            assert result == (False, False)
            assert calls == (['capture','publish','continuation'] if origin == 'typed'
                             else ['capture','continuation','background'])
    asyncio.run(run())
