"""Independent frame producer; completed observations join the shared input entry."""
import asyncio
from contextlib import suppress
from pathlib import Path
from time import monotonic, time


def install_vision(app, process, subject_id, deliver, *, captures, record_presence=None, send_gaze=None):
    from jshi.app.capture import DESKTOP
    from aiohttp import web
    vision = process.vision
    queue = asyncio.Queue(maxsize=1)
    # An ordinary observation may be waiting for a conversation to finish.
    # A measured return must still reach the independent quick reviewer.
    returns = asyncio.Queue(maxsize=1)
    gaze = asyncio.Queue(maxsize=1)
    front_view = None
    jobs = {}
    last_session = None
    last_sample = {}
    from .video_history import VideoClip
    video = vision.store.recent_video

    def same_origin(request):
        if request.headers.get('Origin') != f'http://{request.host}':
            raise web.HTTPForbidden(text='视觉操作需要同源请求')

    async def page(request):
        return web.FileResponse(Path(__file__).with_name('vision_ui.html'))

    def live_field(owner, environment):
        from .store import image_current
        source = (environment.get('envelope') or {}).get('source')
        if owner.source.kind == 'phone':
            prefix = 'phone-' + owner.source.device_id + '-'
            if source not in (prefix+'user', prefix+'environment'):
                return None
        elif owner.source != DESKTOP or source != 'browser':
            return None
        if not image_current(environment, time()):
            return None
        frame = environment['frame']
        if not vision.store.frame_is_live(subject_id, frame, owner.capture_id):
            return None
        field = vision.store.recent_field(subject_id, anchor_frame=frame)
        # The capture can switch cameras while the narrative is being assembled.
        if field['as_of'] != environment['captured'] or not vision.store.frame_is_live(subject_id, frame, owner.capture_id):
            return None
        return {'description':field['description'], 'formed_at':(field['formed_through'] or {}).get('captured'),
                'as_of':field['as_of']}

    async def state(request):
        owner = captures.active
        include_field = request.query.get('include_field') == '1'
        environment = await asyncio.to_thread(vision.store.latest_sample, subject_id, read_only=include_field)
        if environment and (environment.get('envelope') or {}).get('source') != 'photo':
            brief = await asyncio.to_thread(vision.store.jev_background, subject_id, environment['frame'])
            if brief and brief['kind'] != 'same' and brief['captured'] > (environment.get('described_at') or 0):
                environment['recent_brief'] = {key: brief[key] for key in ('captured', 'text')}
        errors = await asyncio.to_thread(vision.store.errors, subject_id)
        profiles = getattr(process, 'profiles', None)
        people = await asyncio.to_thread(profiles.list) if profiles else ()
        people = sorted((p for p in people if getattr(p, 'status', '') != 'rejected'),
                        key=lambda p: getattr(p, 'status', '') != 'confirmed')
        preference = await asyncio.to_thread(vision.store.field_preference, subject_id)
        field = None
        if include_field and owner and owner.accepting and environment:
            field = await asyncio.to_thread(live_field, owner, environment)
        active = captures.active
        if active is not owner or (active and not active.accepting):
            environment = field = None
        capture = {'kind':active.source.kind, 'id':active.capture_id} if active and active.accepting else None
        return web.json_response({'environment':environment, **({'environment_field':field} if include_field else {}),
            'video_review':video.capability,
            'people':[{'object_id':p.object_id,'label':p.label} for p in people],
            'face_enabled':vision.config.face_enabled, 'portrait_enabled':vision.config.portrait_enabled,
            'cognition_images':vision.config.cognition_images,
            'jev_field_mode':'text',
            'jev_field_preference': preference,
            'sample_seconds':vision.config.sample_seconds, 'model':vision.model_name,
            'refresh_strategy':'adaptive' if vision.local_model and vision.config.refresh_strategy=='auto' else 'change',
            'detector':vision.config.detector,
            'errors':errors, 'server_time':time(),
            'voice_active':capture is not None, 'capture':capture}, headers={'Cache-Control':'no-store'})

    async def submit(request):
        same_origin(request)
        source = request.headers.get('X-Visual-Source', 'browser')
        token = request.headers.get('X-Device-Stream')
        session = captures.resolve(DESKTOP, token)
        # A manually attached photo is an explicit desktop action in this conversation.
        if source == 'photo' and captures.active and captures.active.controller_token == token:
            session = captures.active
        if session is None:
            raise web.HTTPConflict(text='只有当前语音连接可以发送画面')
        if source not in {'browser', 'photo'}:
            raise web.HTTPBadRequest(text='未知桌面画面来源')
        return await accept_frame(request, source=source, session=session)

    def gaze_callback(session, channel_active, captured, source_time):
        # The detector runs in a worker. Check the camera grant on the host loop,
        # including when a queued point is finally written to the display.
        loop = asyncio.get_running_loop()
        capture_id, owner, view = session.capture_id, session.source, front_view

        def active():
            return (view is front_view and session is captures.active and session.accepting and owner == session.source
                    and capture_id == session.capture_id and channel_active() and -.25 <= time() - captured <= 1.2)

        def enqueue(point):
            if gaze not in jobs or not active():
                return
            if gaze.full():
                gaze.get_nowait()
                gaze.task_done()
            gaze.put_nowait((active, owner.device_id, {'type':'gaze', 'at':source_time, 'point':point}))

        def report(point):
            with suppress(RuntimeError):  # The loop can close while a detection finishes.
                loop.call_soon_threadsafe(enqueue, point)
        return report

    async def watch_gaze():
        while True:
            active, device_id, event = await gaze.get()
            try:
                if active():
                    async with asyncio.timeout(.25):
                        await send_gaze(device_id, event)
            except (OSError, RuntimeError):  # Includes transport disconnects and timeouts.
                pass
            finally:
                gaze.task_done()

    async def accept_frame(request, *, source, session, max_age=None, channel_active=lambda: True):
        nonlocal last_session, front_view
        if session is not captures.active or not session.accepting or not channel_active():
            raise web.HTTPConflict(text='采集会话已结束')
        if session is not last_session:
            last_sample.clear()
            last_session = session
        started = monotonic()
        interval = vision.config.sample_seconds
        video_run = request.headers.get('X-Video-Run', '')
        if video_run and (len(video_run) > 64 or not video_run.isascii() or not video_run.replace('-', '').isalnum()):
            raise web.HTTPBadRequest(text='视频采集标识无效')
        if request.content_type in ('video/webm', 'video/mp4'):
            if not video.capability['supported'] or not video_run or source == 'photo':
                raise web.HTTPBadRequest(text='本来源没有启用近期视频')
            try:
                offset = float(request.headers.get('X-Clock-Offset', '0'))
                start = float(request.headers['X-Captured-At']) + offset
                end = float(request.headers['X-Video-End']) + offset
                data = await request.read()
                if session is not captures.active or not session.accepting or not channel_active():
                    raise web.HTTPConflict(text='视频采集会话已结束')
                video.add(VideoClip((subject_id, session.capture_id, source, video_run), start, end,
                                    'webm' if request.content_type == 'video/webm' else 'mp4', data))
            except (ValueError, KeyError) as exc:
                raise web.HTTPBadRequest(text='视频片段无效或已过期') from exc
            return web.json_response({'accepted':True}, status=202)
        if request.content_type != 'image/jpeg' and video_run:
            raise web.HTTPBadRequest(text='无效的视觉采集格式')
        # Browser intervals have delivery jitter, including the upload itself.
        if started - last_sample.get(source, float('-inf')) < interval - min(.1, .05 * interval):
            raise web.HTTPTooManyRequests(text='采样过于频繁')
        try:
            from jshi.core.media import map_source_time
            source_time = float(request.headers.get('X-Captured-At', time()))
            offset = float(request.headers.get('X-Clock-Offset', '0'))
            uncertainty = float(request.headers.get('X-Clock-Uncertainty', '0'))
            captured = map_source_time(source_time, offset)
            import math
            if not math.isfinite(uncertainty) or uncertainty < 0 or not math.isfinite(captured) or captured <= 0 or captured > time()+60:
                raise ValueError('invalid capture time')
            data = await request.read()
            if len(data) > vision.config.max_image_bytes:
                raise ValueError('图片过大')
            if session is not captures.active or not session.accepting or not channel_active():
                raise web.HTTPConflict(text='采集会话已结束')
            if max_age is not None and time() - captured > max_age + min(uncertainty, 1):
                raise web.HTTPRequestTimeout(text='跳过过期的手机画面')
            feedback = {}
            if (send_gaze and session.source.kind == 'phone' and source == f'phone-{session.source.device_id}-user'
                    and (vision.config.face_enabled or vision.config.detector == 'yolo')):
                if front_view is None:
                    front_view = object()
                feedback['on_gaze'] = gaze_callback(session, channel_active, captured, source_time)
            else:
                front_view = None
            accepted = await asyncio.to_thread(vision.submit, subject_id, data, captured, source, **feedback,
                clock={'capture_id':session.capture_id, 'source_time':source_time,'clock_offset':offset,'clock_uncertainty':uncertainty,
                       **({'video_run':video_run} if video_run and source!='photo' else {})})
            if session is not captures.active or not session.accepting or not channel_active():
                raise web.HTTPConflict(text='采集会话已结束')
            if accepted is False:
                return web.json_response({'accepted':False, 'reason':'过期或重复采样'})
            last_sample[source] = started
        except (ValueError, RuntimeError) as exc:
            raise web.HTTPBadRequest(text=str(exc))
        return web.json_response({'accepted':True}, status=202)

    async def photo(request):
        try:
            data = await asyncio.to_thread(vision.store.image, request.match_info['frame'], subject_id)
        except KeyError:
            raise web.HTTPNotFound(text='照片不可用')
        return web.Response(body=data, content_type='image/jpeg', headers={'Cache-Control':'no-store'})

    async def recent_field(request):
        def read():
            profiles = getattr(process, 'profiles', None)
            names = {p.object_id:p.label for p in profiles.list() if p.status != 'rejected'} if profiles else {}
            field = vision.store.recent_field(subject_id, label=names.get)
            newest = field['pending'] or field['frames']
            field['jev_background'] = vision.store.jev_background(subject_id, newest[-1]['frame']) if newest else None
            return field
        return web.json_response(await asyncio.to_thread(read), headers={'Cache-Control':'no-store'})

    async def field_preference(request):
        same_origin(request)
        try:
            value = await request.json()
            await asyncio.to_thread(vision.store.set_field_preference, subject_id, value['mode'])
        except (ValueError, TypeError, KeyError) as exc:
            raise web.HTTPBadRequest(text='请选择可用的视觉观察输入方式') from exc
        return web.json_response({'mode': value['mode'], 'effective_mode':'text'})

    async def field_history(request):
        return web.json_response(await asyncio.to_thread(vision.store.field_history, subject_id),
                                 headers={'Cache-Control':'no-store'})

    async def memories(request):
        return web.json_response({'observations':await asyncio.to_thread(vision.store.memories, subject_id)}, headers={'Cache-Control':'no-store'})

    async def interpret(request):
        same_origin(request)
        try:
            payload = await request.json()
            frame = str(payload['frame'])
            question = str(payload.get('question', '重新描述照片里的环境'))[:1000]
            if not await asyncio.to_thread(vision.request_action, subject_id, f'回看照片 {frame}：{question}'):
                raise ValueError('照片不可用或观察任务正忙')
        except (ValueError, KeyError, TypeError) as exc:
            raise web.HTTPBadRequest(text=str(exc))
        return web.json_response({'accepted':True}, status=202)

    def publish_annotation(revision, kind, frame, update):
        from datetime import datetime
        if revision is None or not getattr(process, 'pending_scene', None):
            return
        at = datetime.fromtimestamp(vision.store.frame(frame, subject_id)['captured']).astimezone()
        process.pending_scene.append_updates(subject_id, f'visual-label:{kind}:{revision}',
            [{'scope': at.strftime('%Y-%m-%d %H:%M:%S')+' 拍摄的画面', 'understanding':update,
              'basis':'用户在环境观察页标注这张图片'}], source='visual_annotation')

    async def label_place(request):
        same_origin(request)
        try:
            payload = await request.json()
            place = payload['place']
            if not isinstance(place, str) or not 0 < len(place.strip()) <= 100:
                raise ValueError('地点名称须为 1 至 100 字')
            place, frame = place.strip(), str(payload['frame'])
            revision = await asyncio.to_thread(vision.store.record_place, subject_id, frame, place,
                        '地点名称', place, 'manual-place:'+frame)
            await asyncio.to_thread(publish_annotation, revision, 'place', frame, '这张画面的地点标注为'+place)
        except (KeyError, TypeError, ValueError) as exc:
            raise web.HTTPBadRequest(text=str(exc))
        return web.json_response({'place': place})

    async def association_frames(request):
        if request.headers.get('Sec-Fetch-Site') == 'cross-site':
            raise web.HTTPForbidden(text='人物关联需要同源请求')
        enabled = vision.config.face_enabled and vision.config.portrait_enabled
        if request.query.get('current') == '1':
            data = (await asyncio.to_thread(vision.store.current_association, subject_id)
                    if enabled else dict(faces=[], valid_for_ms=0, stream=''))
        else:
            data = dict(faces=await asyncio.to_thread(vision.store.association_frames, subject_id) if enabled else [])
        return web.json_response(data, headers={'Cache-Control':'no-store'})

    async def associate_face(request):
        same_origin(request)
        try:
            payload = await request.json()
            object_id = str(payload['object_id'])
            profile = process.profiles.get(object_id)
            if profile is None or getattr(profile, 'status', None) == 'rejected':
                raise ValueError('人物不存在')
            current = payload.get('current', False)
            if not isinstance(current, bool):
                raise ValueError('无效的面孔绑定方式')
            revision = await asyncio.to_thread(vision.associate_face, subject_id, str(payload['frame']),
                                    str(payload['face']), object_id, basis='manual', current=current)
            await asyncio.to_thread(publish_annotation, revision, 'face', str(payload['frame']),
                                    '画面中所选面孔关联到'+profile.label)
        except (KeyError, ValueError, TypeError) as exc:
            raise web.HTTPBadRequest(text=str(exc))
        return web.json_response({'associated':True})

    async def archive(request):
        if request.headers.get('Sec-Fetch-Site') == 'cross-site':
            raise web.HTTPForbidden(text='视觉档案需要同源请求')
        from urllib.parse import quote
        tiers, places = await asyncio.to_thread(vision.store.archive_catalog, subject_id)
        profiles = getattr(process, 'profiles', None)
        people = await asyncio.to_thread(profiles.list) if profiles else ()
        owners = [('person',p.object_id,p.label) for p in people] + [('place',p,p) for p in places]
        kind, owner = request.query.get('kind'), request.query.get('owner')
        if request.method == 'POST':
            same_origin(request)
            if (kind, owner) not in {(k,v) for k,v,_ in owners}:
                raise web.HTTPBadRequest(text='未知档案')
            tier = (await request.json()).get('tier')
            if tier not in ('ordinary','important'):
                raise web.HTTPBadRequest(text='档位无效')
            await asyncio.to_thread(vision.store.set_archive_tier, subject_id, kind, owner, tier)
            tiers[kind,owner] = tier
        pictures, findings = [], []
        portrait_usage = None
        if (kind, owner) in {(k,v) for k,v,_ in owners}:
            from .archive import IMPORTANT_ONLY, photo_date
            cards, findings = await asyncio.to_thread(vision.archive_experience.read, subject_id, kind, owner, wait=True)
            # The tier can change while the background archive review runs.
            important = kind == 'person' and await asyncio.to_thread(vision.store.important_person, subject_id, owner)
            if kind == 'person':
                from jshi.recognition.photos import PersonPhotos
                tiers[kind, owner] = 'important' if important else 'ordinary'
                photos = PersonPhotos(vision.store.root.parent)
                portrait_usage = await asyncio.to_thread(photos.usage, subject_id, owner)
            for card in cards:
                if card['kind'] in IMPORTANT_ONLY and not important:
                    continue
                if card['key'].startswith('portrait:'):
                    url = '/api/vision/portrait/'+quote(owner,safe='')+'/'+card['key'].removeprefix('portrait:')
                else:
                    url = '/api/vision/photo/'+card['frame']
                pictures.append(dict(key=card['key'],url=url,label=card['kind'],captured=card['captured'],
                                     time_label=photo_date(card['captured']),
                                     description=card.get('archive_description') or card['description']))
        entries = [dict(kind=k,owner=v,label=label,tier=tiers.get((k,v),'ordinary')) for k,v,label in owners]
        result = dict(entries=entries, pictures=pictures, findings=findings)
        if portrait_usage is not None:
            result['portrait_usage'] = portrait_usage
        return web.json_response(result, headers={'Cache-Control':'no-store'})


    async def portrait(request):
        from jshi.recognition.photos import PersonPhotos
        photos = PersonPhotos(vision.store.root.parent)
        owner = request.match_info['owner']
        # A link from a previous view must respect a subsequent downgrade.
        photo = request.match_info['photo']
        image = await asyncio.to_thread(photos.image, subject_id, owner, photo, include_track_context=False)
        if not image and await asyncio.to_thread(vision.store.important_person, subject_id, owner):
            image = await asyncio.to_thread(photos.image, subject_id, owner, photo)
        if not image:
            raise web.HTTPNotFound()
        return web.Response(body=image,content_type='image/jpeg',headers={'Cache-Control':'no-store'})

    async def compare(request):
        same_origin(request)
        try:
            payload = await request.json()
            result = await asyncio.to_thread(vision.compare_images, subject_id,
                str(payload['previous_frame']), str(payload['current_frame']))
        except (KeyError, ValueError, TypeError, RuntimeError) as exc:
            raise web.HTTPBadRequest(text=str(exc))
        return web.json_response(result)

    async def watch(queue):
        while True:
            _, environment, quiet = await queue.get()
            try:
                decision = {'observation_only':True} if quiet else {}
                if record_presence and (environment.get('field') or {}).get('presence_change'):
                    decision['observation_recorded'] = True
                await deliver(environment, decision)
            except Exception as exc:
                await asyncio.to_thread(vision.store.error, subject_id, exc)
            finally:
                queue.task_done()

    async def start(app):
        loop = asyncio.get_running_loop()
        def enqueue(s, quiet=False):
            returning = (s.get('field') or {}).get('presence_change') in ('detected', 'recognized_again')
            target = returns if returning else queue
            if target not in jobs or jobs[target].done():
                return
            session = captures.active
            capture_id = session.capture_id if session else None
            if target.full():
                previous_capture, pending, pending_quiet = target.get_nowait()
                target.task_done()
                if quiet and not pending_quiet and capture_id == previous_capture:
                    s, quiet = pending, False
                elif ((pending.get('field') or {}).get('initiative') and not (s.get('field') or {}).get('initiative')
                        and (pending.get('envelope') or {}).get('source') == (s.get('envelope') or {}).get('source')
                        and capture_id == previous_capture and time()-pending['captured'] < 12):
                    s, quiet = pending, pending_quiet
            target.put_nowait((capture_id, s, quiet))
        def update(snapshot):
            field = snapshot.get('field') or {}
            if record_presence and field.get('presence_change'):
                # A real transition belongs to its original samples even while the
                # conversational delivery queue is busy and coalescing refreshes.
                recorded = record_presence(snapshot)
                if not recorded:
                    return
                if not field.get('initiative'):
                    loop.call_soon_threadsafe(enqueue, snapshot, True)
                    return
            loop.call_soon_threadsafe(enqueue, snapshot)
        vision.on_update = update
        vision.on_quiet_observation = lambda s: loop.call_soon_threadsafe(enqueue, s, True)
        for target in (queue, returns):
            jobs[target] = asyncio.create_task(watch(target))
        if send_gaze:
            jobs[gaze] = asyncio.create_task(watch_gaze())

    async def close(app):
        nonlocal front_view
        front_view = None
        vision.wants_scene_followup = None
        vision.on_update = None
        vision.on_quiet_observation = None
        for job in jobs.values():
            job.cancel()
        await asyncio.gather(*jobs.values(), return_exceptions=True)
        jobs.clear()
        await asyncio.to_thread(vision.close)

    app.on_startup.append(start)
    async def trim_video(app):
        async def prune():
            while True:
                await asyncio.sleep(1)
                video.prune()
        task = asyncio.create_task(prune())
        try:
            yield
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            video.clear(subject_id)
    app.cleanup_ctx.append(trim_video)
    app.on_cleanup.append(close)
    app.router.add_get('/api/vision/archives',archive)
    app.router.add_post('/api/vision/archives',archive)
    app.router.add_get('/api/vision/portrait/{owner}/{photo}',portrait)
    app.router.add_get('/vision', page)
    app.router.add_get('/api/vision', state)
    app.router.add_post('/api/vision/frame', submit)
    app.router.add_get('/api/vision/photo/{frame}', photo)
    app.router.add_post('/api/vision/field-preference', field_preference)
    app.router.add_get('/api/vision/field', field_history)
    app.router.add_get('/api/vision/recent-field', recent_field)
    app.router.add_get('/api/vision/memories', memories)
    app.router.add_post('/api/vision/interpret', interpret)
    app.router.add_post('/api/vision/label-place', label_place)
    app.router.add_post('/api/vision/associate-face', associate_face)
    app.router.add_get('/api/vision/association-frames', association_frames)
    app.router.add_post('/api/vision/compare', compare)
    return accept_frame
