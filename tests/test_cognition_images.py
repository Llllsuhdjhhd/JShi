"""Isolated visual receipts. Never open a live profile or a model."""
from dataclasses import replace
from io import BytesIO
from time import time
import json

import pytest

from jshi.vision import VisionStore, VisionConfig
from jshi.core.withdrawal_records import Withdrawal

Image = pytest.importorskip('PIL.Image')


@pytest.fixture
def store(tmp_path):
    return VisionStore(tmp_path / 'vision', VisionConfig(retention_seconds=1))


def jpeg(color='blue'):
    out = BytesIO()
    Image.new('RGB', (1200,800),color).save(out,'JPEG')
    return out.getvalue()


def current(store, color='blue', role='current', ref='M1'):
    frame = store.add_frame('stone', jpeg(color), time()-20)
    return dict(frame=frame, role=role, ref=ref, data=store.image(frame,'stone'))


def send(store, *pictures, activity='a', attempt=1, source='fact', status='accepted'):
    return store.record_cognition_images('stone', [source], activity, attempt, pictures, status=status)


def test_many_roles_and_retries_share_pixels_without_replacing_the_current_frame(store):
    previous = current(store,'red','recent','M2')
    latest = current(store)
    video = dict(role='video_frame',ref='M3',data=jpeg('green'),captured=time()-4)
    rows = send(store,latest,previous,video,dict(latest,role='recent'))
    assert [r['retention'] for r in rows] == ['saved','saved','saved','reused']
    assert [r['ref'] for r in rows] == ['M1','M2','M3','M1']
    assert rows[2]['captured']==video['captured'] and rows[2]['frame']
    assert 'data' not in rows[0] and 'base64' not in json.dumps(rows)
    assert send(store,latest,previous,video,dict(latest,role='recent')) == rows
    assert send(store,video,attempt=2)[0]['frame']==rows[2]['frame']
    assert len(store.cognition_images('stone','a'))==5 and not store.cognition_images('other','a')
    assert len(store.associated_many('stone', [(['fact'],'')],images_only=True)[0])==3
    with store.db() as db:
        assert db.execute('select frame from sample_current').fetchone()[0]==latest['frame']
        assert db.execute('select count(*) from visual_views').fetchone()[0]==3
        assert db.execute('select count(*) from frames').fetchone()[0]==3
    store.record_delivery('stone', {'s':store.associated('stone',['fact'])}, {}, segment_sources={'s':['fact']})
    store.cleanup()
    assert all(r['available'] for r in store.cognition_images('stone','a'))
    with Image.open(BytesIO(store.image(previous['frame'],'stone'))) as im:
        assert max(im.size)==512


def test_cropped_focus_and_historical_images_do_not_rebind_past_as_current(store):
    src = current(store)
    box = [0.,0.,.5,.5]
    frame = src['frame']
    crop = dict(role='focus_detail', target='书', region=box, frame=frame, ref='M2',
                data=store.focus_detail('stone', frame,box)[0])
    rows = send(store,src,crop)
    assert all(item['retention']=='saved' for item in rows)
    assert store.focus_targets('stone',frame)==[('书',box)]
    current(store,'red')
    store.cleanup()
    assert store.memory_view('stone',frame,'书',box)==crop['data']
    old = dict(src,role='memory_overview',data=store.memory_view('stone',frame))
    prior = send(store,old,dict(crop,role='memory_crop'),activity='b',source='another')
    assert all(row['reason']=='historical' and row['available'] for row in prior)
    assert not store.associated('stone',['another']) and not store.was_presented('stone',['another'],frame)
    assert prior[0]['captured']==rows[0]['captured']
    assert send(store,dict(src,role='focus_detail',region=box,target='另一区域'),
                activity='released')[0]['reason']=='original_released'


def test_rejections_missing_frames_and_capacity_have_distinct_outcomes(store):
    src = current(store)
    for attempt, status in enumerate(('rejected','unknown'),1):
        row, = send(store,src,status=status,attempt=attempt)
        assert row['retention']=='skipped' and row['status']==status and not row['available']
    assert not store.was_presented('stone',['fact'],src['frame'])
    store.config = replace(store.config,memory_bytes=1)
    wrong = dict(src,frame='missing')
    rows = send(store,src, wrong,dict(src,data=jpeg('red')),dict(role='video_frame',ref='M4',
                captured=time()-10,data=jpeg('green')), attempt=3)
    assert [r['reason'] for r in rows]==['capacity','missing_frame','pixels_mismatch','capacity']
    assert not any(r['available'] for r in rows)
    assert store.was_presented('stone',['fact'],src['frame'])
    assert not store.associated_many('stone',[(['fact'],'')],images_only=True)[0]
    with store.db() as db:
        assert db.execute('select count(*) from frames').fetchone()[0]==1
    with pytest.raises(ValueError):
        send(store,src,attempt=2)


def test_wrong_subject_unavailable_still_and_invalid_crop_do_not_create_visual_owners(store):
    src = current(store)
    foreign = store.record_cognition_images('another',['dup'],'a',1,[src])
    assert foreign[0]['reason']=='missing_frame' and not foreign[0]['available']
    assert not store.was_presented('another',['dup'],src['frame'])
    bad = dict(role='video_frame',ref='M1',data=b'bad',captured=time()-5)
    unknown = dict(role='video_frame',ref='M2',data=jpeg())
    crop = dict(src,role='focus_detail',region=[0.,0.,1.,-1.],target='标题',ref='M3')
    rows = send(store,bad,unknown,crop,src)
    assert [r['reason'] for r in rows] == ['invalid_image','missing_frame','invalid_crop','overview']
    assert rows[1]['captured'] is None and rows[3]['available']
    assert store.focus_targets('stone',src['frame'])==[]


def test_frame_withdrawal_and_retry_never_restore_pixels_or_rebind_history(store,tmp_path):
    src = dict(role='video_frame',ref='M1',captured=time()-5,data=jpeg())
    frame = send(store,src)[0]['frame']
    old = dict(src,frame=frame,role='memory_overview',data=store.memory_view('stone',frame))
    send(store,old,activity='b',source='other')
    action = Withdrawal(tmp_path,'stone','field_frame',frame,'original')
    assert action.run(write=False)['counts']['cognition_images']==2
    assert action.run(write=True)['matched']
    assert not store.cognition_images('stone','a') and not store.cognition_images('stone','b')
    assert not store.was_presented('stone',['fact'],frame)
    assert send(store,src)==[]
    with pytest.raises(KeyError):
        store.image(frame,'stone')


def test_history_withdrawal_releases_only_its_own_attachments(store,tmp_path):
    src = dict(role='video_frame',ref='M1',captured=time()-3,data=jpeg())
    frame = send(store,src)[0]['frame']
    send(store,src,activity='b',source='second')
    for name in ['fact','second']:
        action = Withdrawal(tmp_path,'stone','history',name,'original')
        assert action.run(write=True)['counts']['cognition_images']==1
        assert not store.was_presented('stone',[name],frame)
        if name=='fact':
            assert store.cognition_images('stone','b')[0]['available']
            assert send(store,src)==[]
    with store.db() as db:
        assert not db.execute('select 1 from assets').fetchone()
