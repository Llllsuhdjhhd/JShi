from jshi.vision.service import VisionService
from jshi.recognition.photos import PersonPhotos
from jshi.vision.archive import photo_date
from tests.test_vision import image, store, snapshot, process


class Review:
    def __init__(self):
        self.calls = []

    def review_archive(self, kind, inputs):
        self.calls.append((kind,inputs))
        return {'descriptions':[f'画面 {i}' for i,_ in enumerate(inputs)], 'findings':[
            {'scope':'整体','text':'两个视角可见不同的桌面。','photos':[1,2]}] if len(inputs)>1 else []}


def test_archive_resolves_summary_to_dated_photos_and_invalidates_correction(store):
    model = Review()
    service = VisionService(store,store.config,model)
    try:
        store.set_archive_tier('stone','place','书房','important')
        s1 = snapshot(store,'red',1_700_000_000,'红桌')
        s2 = snapshot(store,'blue',1_710_000_000,'蓝桌')
        for s in (s1,s2):
            store.record_place('stone',s['frame'],'书房',s['description'],s['description'],s['id'])
        cards, finds = service.archive_experience.read('stone','place','书房',wait=True)
        assert [row['description'] for row in cards]==['红桌','蓝桌']
        assert [i[1] for i in model.calls[0][1]]==[photo_date(s1['captured']),photo_date(s2['captured'])]
        assert finds[0]['photos']==[row['key'] for row in cards]
        assert service.archive_experience.note('stone','place','书房').startswith('整体')
        assert len(model.calls)==1
        store.record_place('stone',s2['frame'],'会客室','蓝桌','蓝桌','更正')
        corrected, finds = service.archive_experience.read('stone','place','书房',wait=True)
        assert [row['description'] for row in corrected]==['红桌']
        assert not finds
    finally:
        service.close()


def test_confirmed_crops_and_original_capture_times_only(store):
    model = Review()
    service = VisionService(store,store.config,model)
    try:
        photos = PersonPhotos(store.root.parent)
        photos.put('stone','lux',image('green'),captured=100,status='candidate')
        photos.put('stone','lux',image('red'),status='confirmed')
        photos.put('other','lux',image('blue'),captured=300,status='confirmed')
        cards, finds = service.archive_experience.read('stone','person','lux',wait=True)
        assert len(cards)==2 and len(model.calls[0][1])==1
        assert model.calls[0][1][0][:3]==('参考照','拍摄时间未知','人工选取的人物参考照片。')
        assert not finds
    finally:
        service.close()


def test_recall_carries_event_findings_alongside_timestamped_overviews(store, process):
    from dataclasses import replace
    from tests.test_visual_recall_selection import memory
    service = VisionService(store,replace(store.config,cognition_images=True),Review())
    try:
        process.vision=service
        for index,color in enumerate(['blue','green']):
            s = snapshot(store,color,1_700_000_000+index,color+'的桌面')
            source = 'visit-'+str(index)
            store.bind('stone',source,s['id'],photo_candidate=True)
            store.record_delivery('stone',{'visit':[s]},{'visit':['event']})
        cards, findings = service.archive_experience.read('stone','event','event', wait=True)
        assert len(findings)==1 and len(cards)==2
        state=replace(process.assemble_current_state('stone','那天看到了什么？'),prompt_level=1,
                      fragments=(memory('event',()),))
        result=process._recall_media(state)
        assert '经历照片归纳：整体' in result.fragments[0].content
        assert all(photo_date(card['captured']) in result.fragments[0].content for card in cards)
        assert {part['reference'] for part in result.input_parts if part['role']=='memory_overview'}=={card['frame'] for card in cards}
    finally:
        service.close()


def test_archive_failure_keeps_observation_and_photo(store):
    class Invalid:
        def review_archive(self, kind, inputs):
            return {'descriptions':['撰写中的一张图'], 'findings':[{'scope':'整体','text':'趋势','photos':[1]}]}
    service=VisionService(store,store.config,Invalid())
    try:
        s=snapshot(store,'red',1_700_000_000,'桌上一本书')
        store.record_place('stone',s['frame'],'客厅','桌','桌上一本书','一次')
        cards, findings=service.archive_experience.read('stone','place','客厅',wait=True)
        assert not findings and cards[0]['description']=='桌上一本书'
        assert cards[0]['captured']==s['captured'] and store.memory_view('stone',cards[0]['frame'])
    finally:
        service.close()


def test_yielded_review_requeues_once_and_keeps_original_photo(store):
    from threading import Event
    from jshi.models.mlx_scheduler import LocalQueueBusy

    retrying, release = Event(), Event()
    calls = []

    class Busy(Review):
        def local_vision_route(self):
            return 'local', 'local-endpoint'

        def review_archive(self, kind, inputs):
            calls.append(inputs)
            if len(calls) == 1:
                raise LocalQueueBusy(0)
            retrying.set()
            assert release.wait(3)
            return super().review_archive(kind, inputs)

    # The local first choice has a cloud fallback. Yielding must not
    # reserve the fallback budget again or fall through to that provider.
    service = VisionService(store, store.config, Busy())
    archive = service.archive_experience
    archive.RETRY_DELAY = 0
    try:
        s = snapshot(store, 'red', 1_700_000_000, '桌上一本书')
        store.record_place('stone', s['frame'], '客厅', '桌', s['description'], '一次')
        cards, findings = archive.read('stone', 'place', '客厅', wait=True)
        assert not findings and 'archive_description' not in cards[0]
        assert retrying.wait(2)
        assert archive.note('stone', 'place', '客厅') == ''
        release.set()
        cards, _ = archive.read('stone', 'place', '客厅', wait=True)
        assert len(calls) == 2 and calls[0] == calls[1]
        assert cards[0]['frame'] == s['frame'] and cards[0]['archive_description'] == '画面 0'
        with store.db() as db:
            assert db.execute('select count(*) from calls').fetchone()[0] == 1
    finally:
        release.set()
        service.close()


def test_reassigned_photo_cannot_be_cached_by_stale_archive_job(store):
    s = snapshot(store, 'red', 1_700_000_000, '桌上一本书')
    store.record_place('stone', s['frame'], '客厅', '桌', s['description'], '一次')

    class Reassigned(Review):
        def review_archive(self, kind, inputs):
            store.record_place('stone', s['frame'], '书房', '桌', s['description'], '更正')
            return super().review_archive(kind, inputs)

    service = VisionService(store, store.config, Reassigned())
    try:
        assert service.archive_experience.read('stone', 'place', '客厅', wait=True) == ([], [])
        with store.db() as db:
            assert not db.execute('select 1 from archive_captions').fetchone()
            assert not db.execute('select 1 from archive_reviews').fetchone()
    finally:
        service.close()


def test_ordinary_place_keeps_first_and_later_visit_with_same_layout(store):
    start = 1_700_000_000
    def visit(offset, color):
        shot = snapshot(store,color,start+offset,'同一桌边')
        store.record_place('stone',shot['frame'],'书房','桌','书房中的桌',str(offset))
        return shot['frame']
    first = visit(0,'red')
    visit(3,'yellow')
    visit(90000,'green')
    latest = visit(190000,'blue')
    assert store.archive_frames('stone','place','书房')==[first,latest]


def test_later_face_match_is_retained_after_enrollment_is_full(store, confirm_people):
    confirm_people(store.root.parent, 'lux')
    from dataclasses import replace
    from jshi.vision.faces import FaceReferences
    lib=FaceReferences(store.root.parent,replace(store.config,portrait_limit=1),important_person=lambda *_:False)
    lib.match_or_enroll('stone',[1,0],image('red'),observed_at=100,frame='first')
    lib.bind('stone','F1','lux',basis='manual')
    for seq,color in enumerate(['green','yellow','blue'],1):
        lib.match_or_enroll('stone',[1,0],image(color),observed_at=100+90000*seq,frame=f'next-{seq}')
    photos=PersonPhotos(store.root.parent).list('stone','lux')
    assert [p['frame'] for p in photos]==['next-3','next-2','next-1','first']
    assert [p['status'] for p in photos]==['candidate','candidate','candidate','confirmed']
    lib.bind('stone','F1','another',basis='manual')
    assert not any(p['basis']=='period_face_match' for p in PersonPhotos(store.root.parent).list('stone','lux'))
