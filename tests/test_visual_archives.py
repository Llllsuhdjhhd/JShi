from time import time

from tests.test_vision import image, store
from jshi.vision.store import VisionStore


def test_archive_ownership_and_tiers_survive_cleanup_and_restart(store):
    old = time() - store.config.retention_seconds - 60
    def place(n, color, feature):
        frame = store.add_frame('stone', image(color), old + n, 'photo')
        snap = store.publish('stone', frame, feature)
        store.record_place('stone', frame, '老家', feature, '老家的'+feature, str(n))
        return frame, snap
    first, snap = place(0, 'red','书架')
    place(1,'blue','窗口')
    assert store.archive_frames('stone','place','老家') == [first]
    store.set_archive_tier('stone','place','老家','important')
    store.set_archive_tier('stone','person','外婆','important')
    second, _ = place(2,'green','门口')
    store.bind('stone','visit',snap['id'],photo_candidate=True)
    store.record_delivery('stone',{'s':[snap]},{'s':['visit-event']},{'s':[first]},
                          segment_sources={'s':['visit']}, interlocutors={'s':'外婆'})
    assert store.archive_frames('stone','person','外婆') == [first]
    assert store.associated_many('stone',[((), 'visit-event')],images_only=True)[0][0]['frame'] == first
    store.cleanup()
    reopened = VisionStore(store.root, store.config)
    assert reopened.archive_frames('stone','place','老家') == [first,second]
    assert reopened.memory_view('stone',first)
    assert reopened.archive_catalog('stone')[0]['person','外婆'] == 'important'
    assert reopened.archive_catalog('other') == ({}, [])
