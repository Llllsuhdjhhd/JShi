"""Replay a local video through the camera entry with a fresh, temporary visual store."""
import argparse
import json
import os
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import monotonic, sleep, time


def replay(video, weights, work, seconds, *, with_environment=False, room_references=()):
    os.environ.setdefault('YOLO_CONFIG_DIR', str(work / 'yolo-config'))
    os.environ.setdefault('MPLCONFIGDIR', str(work / 'mpl'))
    import cv2
    from jshi.vision import VisionConfig, VisionService, VisionStore
    from jshi.vision.brief_model import BriefModel
    from jshi.vision.local import YoloDetector

    config = VisionConfig(processing_mode='five_frame', cloud_enabled=with_environment, portrait_enabled=False,
                          weights=str(weights / 'yolo11n.pt'),
                          face_detector_model=str(weights / 'face_detection_yunet_2023mar.onnx'),
                          face_recognizer_model=str(weights / 'face_recognition_sface_2021dec.onnx'))
    capture = cv2.VideoCapture(str(video))
    samples = []
    try:
        fps = capture.get(cv2.CAP_PROP_FPS)
        if not capture.isOpened() or fps <= 0:
            raise ValueError('视频没有可读取的帧率')
        for index in range(round(seconds / config.sample_seconds) + 1):
            offset = index * config.sample_seconds
            capture.set(cv2.CAP_PROP_POS_FRAMES, round(offset * fps))
            ok, pixels = capture.read()
            if not ok:
                break
            pixels = cv2.resize(pixels, (640, 360))
            ok, jpeg = cv2.imencode('.jpg', pixels, [cv2.IMWRITE_JPEG_QUALITY, 80])
            if not ok:
                raise ValueError('JPEG 编码失败')
            samples.append((offset, jpeg.tobytes()))
    finally:
        capture.release()
    if not samples:
        raise ValueError('视频没有可读取的画面')
    detector = YoloDetector(config.weights)
    detector.detect(samples[0][1])
    published = []
    class ReplayStore(VisionStore):
        def save_jev_background(self, subject, frame, text, *args, **kwargs):
            saved = super().save_jev_background(subject, frame, text, *args, **kwargs)
            if saved:
                captured = self.frame(frame, subject)['captured']
                published.append({'末帧秒':round(captured-start,2), '发布耗时毫秒':round((time()-captured)*1000),
                                  '观察':text})
            return saved
    store = ReplayStore(work / 'vision', config)
    if room_references:
        store.set_capture('replay','references')
        registered = {}
        reference_start = time() - len(room_references) - 60
        for index, (name, photo) in enumerate(room_references):
            frame = store.add_frame('replay',Path(photo).read_bytes(),reference_start+index,
                                    'browser',capture_id='references')
            store.record_place('replay',frame,name,'','隔离回放参考原图',f'reference-{index}',
                               selected_place=registered.get(name,''))
            with store.db() as db:
                registered[name] = db.execute('select place_id from active_place_facts where frame=?',(frame,)).fetchone()[0]
    store.set_capture('replay', 'camera')
    requests = []
    class MeasuredBrief(BriefModel):
        def describe(self, *, context, images, timeout):
            began = monotonic()
            attempt = {'各帧距末图秒':[page['facts']['距末帧秒数'] for page in images]}
            try:
                result = super().describe(context=context,images=images,timeout=timeout)
                attempt['模型原文'] = result
                return result
            except Exception as exc:
                attempt['错误'] = type(exc).__name__
                raise
            finally:
                attempt['调用毫秒'] = round((monotonic()-began)*1000)
                requests.append(attempt)
    service = VisionService(store, config, detector=detector, brief_model=MeasuredBrief(config))
    elapsed = []
    field = {}
    assessments = []
    try:
        if with_environment:
            from jshi.situation.organizer import FieldOrganizer
            from jshi.situation.questions import QuestionLedger
            from jshi.situation.store import SituationStore
            state = SituationStore(work / 'subject.sqlite3')
            def assess(task, *, material, response_schema):
                answer = service.model.background_json(task,material=material,response_schema=response_schema)
                assessments.append({'上次地点':material['上次检查'].get('地点'), '材料':material['新材料'],
                                    '本次地点':dict(answer.get('检查',{}).get('地点',{}))})
                return answer
            organizer = FieldOrganizer(state, QuestionLedger(state.path), assess, on_error=store.error)
            service.field_organizer = organizer
            service.brief_worker.field_summary = organizer.summary
            def submit_material(subject, frame, at, source, material, *, place=''):
                organizer.submit(subject,'session',source,frame,at,material)
            service.on_field_material = submit_material
        start, began = time(), monotonic()
        for offset, image in samples:
            sleep(max(0, began + offset - monotonic()))
            before = monotonic()
            if not service.submit('replay',image,start+offset,'browser',clock={'capture_id':'camera'}):
                raise RuntimeError('回放图像未获接纳')
            elapsed.append((monotonic() - before)*1000)
        service.executor.submit(lambda: None).result(timeout=15)
        if getattr(service, 'people', None):
            service.people.executor.submit(lambda: None).result(timeout=15)
        deadline = monotonic() + config.five_frame_deadline_seconds + 1
        while service.brief_worker.future is not None and monotonic() < deadline:
            sleep(.02)
        if with_environment:
            # Slow work can replace a pending sample while a preceding one completes.
            deadline = monotonic() + 2 * config.timeout_seconds
            while (future := service.online_future) is not None:
                future.result(timeout=max(0,deadline-monotonic()))
            service.room_review.executor.submit(lambda: None).result(timeout=config.timeout_seconds)
            organizer.executor.submit(lambda: None).result(timeout=2 * config.timeout_seconds)
            assessment = state.current('replay','session').get('environment_assessment', {})
            field = {'场版本':assessment.get('version'), '检查':assessment.get('检查',{}), '整理记录':assessments}
    finally:
        service.close()
    with store.db() as db:
        persons = [round(r[0]-start, 2) for r in db.execute("""select f.captured from frames f
            join evidence e on e.frame=f.id where e.module='local_detection' order by f.captured""")]
        environment = None
        if 'environment_sample' in {r[1] for r in db.execute('pragma table_info(frames)')}:
            environment = [round(r[0]-start, 2) for r in db.execute(
                "select captured from frames where capture_id='camera' and environment_sample=1 order by captured")]
        rooms = [json.loads(row[0])['result'] for row in db.execute(
            "select data from evidence where module='fixed_room'")]
    return {'输入帧数':len(samples),'接纳耗时中位毫秒':round(median(elapsed),1),
            '人体采样秒':persons,'环境采样秒':environment,'五帧请求':requests,
            '快看发布':published, **({'房间复核':[r['status'] for r in rooms],
                                   '逐次复核':[{'地点':r['place'],'看到':r['seen'],'到达':r['arrival'],
                                               '依据':r['basis']} for r in rooms],
                                   '环境场':field} if with_environment else {}),
            '错误':store.errors('replay')}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('video', type=Path)
    parser.add_argument('--weights', type=Path, required=True)
    parser.add_argument('--seconds', type=float, default=6)
    parser.add_argument('--with-environment', action='store_true',
                        help='在同一本机端点启用慢看、固定房间复核与环境场，并等待后台任务完成')
    parser.add_argument('--room-reference', nargs=2, metavar=('房间名','JPEG'), action='append', default=[],
                        help='在临时库中登记一张参考图。可重复给同一个房间登记多个视角。')
    args = parser.parse_args()
    if not 0 < args.seconds <= 60:
        parser.error('--seconds must be between 0 and 60')
    if args.room_reference and not args.with_environment:
        parser.error('--room-reference requires --with-environment')
    with TemporaryDirectory() as directory:
        result = replay(args.video, args.weights, Path(directory), args.seconds,
                        with_environment=args.with_environment, room_references=args.room_reference)
        print(json.dumps(result, ensure_ascii=False, indent=2))
