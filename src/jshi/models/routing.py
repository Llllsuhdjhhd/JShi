"""Provider adapters and per-request snapshots for live model routing."""
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from hashlib import sha256
from time import monotonic
from uuid import uuid4
import json
import re
from threading import RLock
from urllib.error import HTTPError
from urllib.error import URLError
from urllib.parse import quote, urlsplit
from urllib.request import Request

from jshi.models.http_pool import retry_slow_headers_for, urlopen
from jshi.models.mlx_scheduler import LocalQueueBusy, background_slot, preempted
from jshi.models.review_budget import ReviewDeferred, _budget as _review_budget, admission

from .base import ModelResponse, deepseek_json_output, model_user_content, rejects_image_input, ImageInputUnsupported
from .prompt import build_system, build_user


MLX_FIELD_ROUTES = {'vision', 'voice_jev_scene', 'write_zone'}
MLX_VISION_ARCHIVES = {'environment_experience', 'vision_archive'}
MLX_FIELD_THINKING_TOKENS = {'minimal': 128, 'low': 256}
# Saved "low" is the 256-token budget. Keep it separate from Qwen4's
# template-level "low", which does not impose a fixed thinking budget.
MLX_QWEN4_EFFORTS = {'native_low': 'low', 'high': 'high', 'xhigh': 'xhigh'}
_review_notice = ContextVar('review_provider_notice', default=None)


def is_qwen4(model):
    return bool(re.match(r'^qwen4(?:$|[-_])', str(model).rsplit('/', 1)[-1], re.I))


class ProviderFailure(RuntimeError):
    def __init__(self, status, retryable, context='', reason=''):
        super().__init__(f'{context+"：" if context else ""}模型服务返回HTTP {status}{"；"+reason if reason else ""}')
        self.status = status
        self.retryable = retryable
        self.reason = reason


class BillingPause(ProviderFailure):
    """A previously rejected account. Other configured providers remain eligible."""
    phase = 'billing_cooldown'

    def __init__(self, label, remaining):
        super().__init__(402, True, label, '计费不可用，已暂停向该账户发送请求')
        self.retry_after = remaining


class _AccountPauses:
    """Shared across live model snapshots and workers, never store a credential."""
    seconds = 60.0

    def __init__(self):
        self._lock = RLock()
        self._until = {}

    @staticmethod
    def key(service):
        url = urlsplit(service['endpoint'])
        key = service.get('api_key') or ''
        return (url.hostname, url.port, sha256(key.encode()).digest())

    def check(self, key, label):
        with self._lock:
            remaining = self._until.get(key, 0) - monotonic()
            if remaining > 0:
                raise BillingPause(label, remaining)
            self._until.pop(key, None)

    def reject(self, key):
        with self._lock:
            now = monotonic()
            self._until = {k: v for k, v in self._until.items() if v > now}
            self._until[key] = now + self.seconds


_account_pauses = _AccountPauses()


class ProviderTimeout(ProviderFailure):
    """A local wait limit, distinct from a provider's HTTP 408."""
    def __init__(self, timeout, context, phase, transport=None):
        self.status = 408
        self.transport = transport or {}
        self.phase = self.transport.get('error_phase', phase)
        # A new attempt would restart the exhausted live turn's wait.
        self.retryable = self.phase not in {'first_text', 'live_response', 'body_stall'}
        stage = {'connect':'连接模型服务', 'request_send':'发送模型请求', 'response_headers':'等待模型响应头'}
        if self.phase == 'first_text':
            self.reason = f'等待语音主认知首段正文超时（总等待上限{timeout:g}秒）'
        elif self.phase == 'live_response':
            self.reason = f'等待语音主认知完整回答超时（总等待上限{timeout:g}秒）'
        elif self.phase == 'body_stall':
            self.reason = f'语音主认知正文流停滞超时（连续{timeout:g}秒未收到新正文）'
        elif self.phase == 'response_body':
            self.reason = f'读取模型回答正文超时（连续{timeout:g}秒未收到数据）'
        else:
            self.reason = f'{stage.get(self.phase, "连接或等待模型响应头")}超时（网络等待上限{timeout:g}秒）'
        RuntimeError.__init__(self, f'{context}：{self.reason}')


_DYNAMIC_SCHEMA_RE = re.compile(r'(?:^|\n)(?:请严格按下面的 JSON Schema 输出：[^\n]*\n)?JSON Schema：[^\n]*')
_DYNAMIC_TIME_RE = re.compile(r'(?:^|\n)【当前时间】[^\n]*')


def _relocate_dynamic_tail(system_text: str, user_content):
    """Move per-turn timestamps and dynamic schemas to user tail so online system prefix stays cacheable."""
    moved = []

    def _collect(match):
        chunk = match.group(0).strip()
        if chunk:
            moved.append(chunk)
        return ''

    cleaned = _DYNAMIC_TIME_RE.sub(_collect, system_text)
    cleaned = _DYNAMIC_SCHEMA_RE.sub(_collect, cleaned)
    if not moved:
        return system_text, user_content
    cleaned = re.sub(r'\n{3,}', '\n\n', cleaned).strip()
    times = [m for m in moved if m.startswith('【当前时间】')]
    schemas = [m for m in moved if not m.startswith('【当前时间】')]
    tail = '\n\n'.join([*times, *schemas])
    if isinstance(user_content, str):
        updated_user = f'{user_content}\n\n{tail}' if user_content else tail
    elif isinstance(user_content, list):
        updated_user = [*user_content, {'type': 'text', 'text': tail}]
    else:
        updated_user = user_content
    return cleaned, updated_user


class ProviderModel:
    # Short-route socket inactivity limit. Main cognition and background routes
    # pass their own limits; this is not an end-to-end latency guarantee.
    DEFAULT_TIMEOUT_S = 7.0
    LIVE_FIRST_TEXT_S = 10.0
    LIVE_RESPONSE_S = 11.0
    LIVE_BODY_STALL_TIMEOUT_S = 15.0

    def __init__(self, service, model, effort=None, max_tokens=None, timeout=None, route=''):
        self.service, self.name = dict(service), model
        self.effort = effort if effort is not None else ('off' if service['protocol'] == 'mlx' else 'low')
        self.max_tokens = max_tokens
        self.timeout = self.DEFAULT_TIMEOUT_S if timeout is None else float(timeout)
        self.route = route

    def _with_timeout(self, timeout):
        return ProviderModel(self.service, self.name, self.effort, self.max_tokens, timeout=timeout, route=self.route)

    def _lowest_effort(self):
        if self.name.startswith('gemini-3'):
            return 'low' if self.name == 'gemini-3.8-flash' else 'minimal'
        return 'off'

    def _for_request(self, request):
        """L3 requests keep prompt and schema; only thinking drops to the model's lowest level."""
        if not getattr(request, 'thinking_off', False) or self.effort == self._lowest_effort():
            return self
        return ProviderModel(self.service, self.name, self._lowest_effort(), self.max_tokens,
                             timeout=self.timeout, route=self.route)

    def _log(self, started, response, *, purpose, stream, usage=None, timings=None, error=None, error_phase=None, first_text_ms=None, queue_ms=None, response_format=None, failed_transport=None, finish_reason=None, body_ready_ms=None, failure=None):
        from .call_log import record, usage_fields
        transport = getattr(response, 'transport', None) or failed_transport or {}
        stage_times = {key: transport[key] for key in (
            "send_attempts", "worker_ready_ms", "headers_ready_ms", "worker_close_ms"
        ) if key in transport}
        if error == "cancelled" and "worker_close_ms" in transport:
            stage_times["cancel_cleanup_ms"] = transport["worker_close_ms"]
        if 'failed_stage_ms' in transport:
            stage_times['failed_stage_ms'] = transport['failed_stage_ms']
        if queue_ms is not None:
            stage_times['local_queue_ms'] = queue_ms
        if isinstance(failure, ProviderFailure):
            stage_times['http_status'] = failure.status if not isinstance(failure, ProviderTimeout) else None
            if isinstance(failure, BillingPause):
                stage_times['send_attempts'] = 0
        if isinstance(failure, LocalQueueBusy):
            stage_times['local_blockers'] = list(failure.blockers)
        if self.service['protocol'] == 'mlx' and isinstance(timings, dict):
            for metric, field in (('prompt_ms', 'prompt_ms'), ('predicted_ms', 'decode_ms')):
                value = timings.get(metric)
                if isinstance(value, (int, float)) and 0 <= value < float('inf'):
                    stage_times[field] = round(value, 1)
        effort = self.effort
        if self.service['protocol'] == 'mlx':
            thinking = self._mlx_thinking(response_format)
            effort = self.effort if thinking['enable_thinking'] else 'off'
            for key in ('thinking_budget', 'reasoning_effort'):
                if key in thinking:
                    stage_times[key] = thinking[key]
        record({'route': self.route, 'purpose': purpose, 'service': self.service.get('label', ''),
                'model': self.name, 'effort': effort, 'stream': stream, 'status': 'error' if error else 'ok',
                **({'error_type': error} if error else {}),
                **({'finish_reason': finish_reason} if isinstance(finish_reason,str) and len(finish_reason)<=64 else {}),
                **({'error_phase': error_phase} if error_phase else {}),
                'timeout_s': self.timeout, **({'first_text_ms':first_text_ms} if first_text_ms is not None else {}),
                **({'body_ready_ms':body_ready_ms} if body_ready_ms is not None else {}),
                'reused': transport.get('reused'), 'connect_ms': transport.get('connect_ms'),
                'headers_ms': transport.get('headers_ms'), 'idle_s': transport.get('idle_s'),
                'stale_retry': transport.get('stale_retry'),
                **({'first_attempt_ms': transport['first_attempt']['failed_stage_ms'],
                    'first_attempt_error': transport['first_attempt']['error_type'],
                    'first_attempt_phase': transport['first_attempt']['error_phase'],
                    'first_attempt_idle_s': transport['first_attempt'].get('idle_s'),
                    'first_attempt_reused': transport['first_attempt'].get('reused'),
                    'first_attempt_cut': transport['first_attempt'].get('cut') or ''}
                   if isinstance(transport.get('first_attempt'), dict) else {}),
                'total_ms': round((monotonic() - started) * 1000, 1), **usage_fields(usage), **stage_times})

    def _timeout(self, phase, cause=None, *, timeout=None):
        limit = self.timeout if timeout is None else timeout
        return ProviderTimeout(limit, self.service['label']+' · '+self.name, phase,
                               getattr(cause, 'transport', None))

    def _mlx_thinking(self, response_format):
        # The vision route also serves foreground photo review. Only its structured
        # observation writes the environment field.
        if self.route == 'vision' and response_format != 'json_object':
            if not isinstance(response_format, dict) or response_format.get('json_schema', {}).get('name') != 'visual_observation':
                return {'enable_thinking': False}
        if budget := MLX_FIELD_THINKING_TOKENS.get(self.effort):
            return {'enable_thinking': True, 'thinking_budget': budget}
        if is_qwen4(self.name) and self.effort in MLX_QWEN4_EFFORTS:
            return {'enable_thinking': True, 'reasoning_effort': MLX_QWEN4_EFFORTS[self.effort]}
        return {'enable_thinking': False}

    def _payload(self, messages, stream=False, max_tokens=None, response_format=None, answer_tokens=None):
        # MLX accepts the explicit schema for this call; other backends use JSON mode.
        schema = response_format if isinstance(response_format, dict) else None
        output_limit = max_tokens or self.max_tokens
        if schema:
            response_format = 'json_object'
        service = self.service
        if service['protocol'] == 'gemini':
            system, contents = [], []
            for message in messages:
                if message['role'] == 'system':
                    system.append({'text':message['content']})
                    continue
                content = message['content']
                parts = [{'text':content}] if isinstance(content, str) else []
                for item in content if isinstance(content, list) else []:
                    if item['type'] == 'text':
                        parts.append({'text':item['text']})
                    elif item['type'] == 'image_url':
                        url = item['image_url']['url']
                        if not url.startswith('data:'):
                            raise ValueError('Gemini图片需要本地内联数据')
                        head, data = url.split(',', 1)
                        parts.append({'inlineData':{'mimeType':head[5:].split(';')[0], 'data':data}})
                contents.append({'role':'model' if message['role']=='assistant' else 'user','parts':parts})
            config = {}
            if response_format == 'json_object':
                config['responseMimeType'] = 'application/json'
            if self.name.startswith('gemini-3'):
                if self.effort == 'off':
                    raise ValueError('Gemini 3不支持完全关闭思考，请选最低或轻量')
                if self.name == 'gemini-3.8-flash' and self.effort == 'minimal':
                    raise ValueError('Gemini 3.8 Flash不支持最低思考，请选轻量')
                config['thinkingConfig'] = {'thinkingLevel':self.effort}
            elif self.name.startswith('gemini-2.5'):
                config['thinkingConfig'] = {'thinkingBudget':{'off':0,'minimal':128,'low':1024,'high':-1}[self.effort]}
            if max_tokens or self.max_tokens:
                config['maxOutputTokens'] = max_tokens or self.max_tokens
            body = {'contents':contents,'generationConfig':config}
            if system: body['systemInstruction'] = {'parts':system}
            endpoint = service['endpoint'].rstrip('/') + '/models/' + quote(self.name, safe='-._')
            endpoint += ':streamGenerateContent?alt=sse' if stream else ':generateContent'
            headers = {'x-goog-api-key':service['api_key']}
        else:
            body = {'model':self.name,'messages':messages,'stream':stream}
            if stream and (service['protocol'] == 'mlx' or 'deepseek.com' in (urlsplit(service['endpoint']).hostname or '')):
                body['stream_options'] = {'include_usage': True}
            if response_format:
                body['response_format'] = {'type': response_format}
            if service['protocol'] == 'mlx':
                body.update(self._mlx_thinking(schema or response_format))
                # Reserve space for a fixed budget without guessing how many
                # tokens Qwen4 will spend at one of its native effort levels.
                if answer_tokens:
                    output_limit = max(answer_tokens, self.max_tokens or 0) + body.get('thinking_budget', 0) + (
                        8192 if 'reasoning_effort' in body else 0)
                elif output_limit:
                    output_limit += body.get('thinking_budget', 0)
                elif self.route == 'introspection' and body.get('enable_thinking'):
                    if 'thinking_budget' in body:
                        output_limit = 2048 + body['thinking_budget']
                    elif 'reasoning_effort' in body:
                        output_limit = 900 + 8192
                if schema:
                    body['response_format'] = schema
                elif self.route == 'vision' and response_format == 'json_object':
                    from jshi.vision.model import observation_format
                    body['response_format'] = observation_format()
            elif service.get('thinking_style')=='qwen':
                body['enable_thinking']=self.effort not in {'off','minimal'}
                if body['enable_thinking']:
                    body['thinking_budget']=512 if self.effort=='low' else 8192
            elif service.get('thinking_supported'):
                body['thinking'] = {'type':'disabled' if self.effort=='off' else 'enabled'}
                if self.effort!='off': body['reasoning_effort'] = self.effort
            if output_limit: body['max_tokens'] = output_limit
            endpoint = service['endpoint'].rstrip('/')
            if not endpoint.endswith('/chat/completions'): endpoint += '/chat/completions'
            headers = {} if service['protocol'] == 'mlx' else {'Authorization':'Bearer '+service['api_key']}
        wire = json.dumps(body, ensure_ascii=False, separators=(',', ':')).encode('utf-8', 'backslashreplace')
        return Request(endpoint, data=wire, headers={**headers,'Content-Type':'application/json',
            'User-Agent':'JShi/1.0 (+Python HTTP client)', 'Accept':'text/event-stream' if stream else 'application/json'})

    def _open(self, request, *, timeout=None):
        account = None
        if self.service['protocol'] != 'mlx':
            account = _account_pauses.key(self.service)
            _account_pauses.check(account, self.service['label'])
        request.retry_after_send = self.service.get("retry_after_send", True)
        request.retry_slow_headers = retry_slow_headers_for(self.name)
        if self.route == 'field_organizer' and self.service['protocol'] != 'mlx':
            # The field writer has a short, shared budget. Only this replaceable
            # inference may abandon a reused connection after five seconds.
            request.field_deadline = monotonic() + self.timeout
        try:
            if timeout is None:
                timeout = getattr(request, 'open_timeout', None)
            return urlopen(request, timeout=self.timeout if timeout is None else timeout)
        except HTTPError as exc:
            transport = getattr(exc.fp, 'transport', None)
            try:
                detail = exc.read(8192).decode('utf8',errors='replace').lower()
            finally:
                exc.close()
            if rejects_image_input(request,exc.code,detail):
                exc.close()
                raise ImageInputUnsupported('当前模型不接受图片输入') from None
            try:
                parsed=json.loads(detail)
                error=parsed.get('error',parsed)
                code=str(error.get('code') or error.get('type') or '') if isinstance(error,dict) else ''
            except (ValueError,AttributeError): code=''
            if not re.fullmatch(r'[a-z0-9_.-]{1,80}',code) or code.startswith('sk-'): code=''
            quota = any(x in detail for x in ('quota','resource_exhausted','credits','insufficient balance','neurons'))
            signature = exc.code==403 and 'error code: 1010' in detail
            reason = ('Cloudflare拒绝客户端标识（1010）' if signature else
                '额度不足或限流' if quota or exc.code==429 else
                '密钥无效或无访问权限' if exc.code in {401,403} else '服务暂时失败或请求无效')
            reason={
                'allocationquota.freetieronly':'免费额度已耗尽且开启了用完即停；付费使用需在百炼关闭该开关并确保账号可计费',
                'arrearage':'百炼账号余额或计费状态异常',
                'accessdenied.unpurchased':'百炼服务尚未开通或没有模型权限',
                'invalidapikey':'API Key无效，请核对地域及接口地址',
            }.get(code,reason)
            if code: reason+='（'+code+'）'
            if exc.code == 402:
                reason = '账户余额不足，请检查额度或切换可用服务' if 'insufficient' in detail else '模型计费不可用，请核对账户或切换可用服务'
                if code:
                    reason += '（' + code + '）'
                if account is not None:
                    _account_pauses.reject(account)
            failure = ProviderFailure(exc.code, exc.code in {402,408,429,500,502,503,504} or signature or (exc.code == 403 and quota),
                self.service['label']+' · '+self.name, reason)
            if exc.code == 402:
                failure.retry_after = _account_pauses.seconds
            failure.transport = transport
            raise failure from None
        except URLError as exc:
            reason = exc.reason
            timed_out = isinstance(reason, TimeoutError) or 'timed out' in str(reason).lower()
            if timed_out or isinstance(exc, TimeoutError):
                raise self._timeout('connection_or_headers', reason) from None
            raise
        except TimeoutError as exc:
            raise self._timeout('connection_or_headers', exc) from None

    def _text(self, result):
        if self.service['protocol']=='gemini':
            return ''.join(p.get('text','') for p in (result.get('candidates') or [{}])[0].get('content',{}).get('parts',[]) if not p.get('thought'))
        return (result.get('choices') or [{}])[0].get('message',{}).get('content','')

    @contextmanager
    def _local_slot(self, purpose):
        with admission(self.service, self._ordinary_slot(purpose), self.timeout) as delay:
            if notify := _review_notice.get():
                _review_notice.set(None)
                notify()
            yield delay

    def _ordinary_slot(self, purpose):
        # Vision subrequests identify their phase in the call log. All still
        # contend for the same local endpoint as the original field writer.
        if self.service['protocol'] == 'mlx' and (self.route == 'vision' or (purpose or self.route) in MLX_FIELD_ROUTES):
            key = purpose or self.route
            priority = (
                0 if key in {'vision', 'visual_slow_group', 'visual_current', 'visual_evidence', 'visual_relation', 'fixed_room'}
                # Live room comparisons yield to the camera (0), but a deferred
                # scene write (10) on another loopback port must not veto them.
                else 5 if key == 'place_unit_recognition'
                else 20 if key in MLX_VISION_ARCHIVES
                else 10
            )
            return background_slot(self.service['endpoint'], timeout=self.timeout, priority=priority, purpose=key)
        return nullcontext()

    @staticmethod
    def _collect_background_response(response, first_text=None, *, archive_endpoint=None):
        """Read reasoning progress on the wire; release only a completed answer."""
        parts, usage, finish = [], None, None
        for line in response:
            if archive_endpoint and not finish and preempted(archive_endpoint, my_priority=20):
                raise LocalQueueBusy(0.0)
            line = line.decode('utf-8').strip()
            if not line.startswith('data:'):
                continue
            payload = line[5:].strip()
            if payload == '[DONE]':
                if finish != 'stop' and not (archive_endpoint and finish == 'length'):
                    raise RuntimeError('后台模型未生成完整正文')
                return {'choices': [{'message': {'content': ''.join(parts)}, 'finish_reason': finish}],
                        'usage': usage}
            event = json.loads(payload)
            if event.get('error'):
                raise RuntimeError('后台模型流返回错误')
            usage = event.get('usage') or usage
            choice = (event.get('choices') or [{}])[0]
            if content := choice.get('delta', {}).get('content'):
                if first_text is not None and content.strip():
                    first_text()
                parts.append(content)
            finish = choice.get('finish_reason') or finish
        raise RuntimeError('后台模型流中途结束，未收到完成标记')

    def chat(self, messages, max_tokens=None, *, response_format=None, purpose='', answer_tokens=None):
        started, response, queue_ms = monotonic(), None, None
        usage, finish, first_text_ms, body_ready_ms = {}, None, None, None
        def note_first_text():
            nonlocal first_text_ms
            if first_text_ms is None:
                first_text_ms = round((monotonic()-started)*1000, 1)
        # The managed vision route receives the schema, not VisionModel's
        # internal scheduling flags. Recover the purpose and archive priority here.
        schema_name = (response_format.get('json_schema', {}).get('name', '')
                       if isinstance(response_format, dict) else '')
        if not purpose and schema_name:
            purpose = schema_name
        archive_endpoint = None
        if (self.route == 'vision' and self.service['protocol'] == 'mlx'
                and purpose in MLX_VISION_ARCHIVES):
            archive_endpoint = self.service['endpoint']
        stream = bool(archive_endpoint) or bool((purpose or self.route) in {'voice_jev_scene', 'memory', 'write_zone'}
                      and self.service['protocol'] == 'chat' and self.service.get('thinking_supported')
                      and self.name.lower().startswith('deepseek-') and self.effort != 'off')
        try:
            payload = self._payload(messages, stream=stream, max_tokens=max_tokens, response_format=response_format,
                                    answer_tokens=answer_tokens)
            if purpose == 'subject_activity' and self.service['protocol'] != 'mlx':
                from jshi.voice.speech_stream import current_main_speech
                if current_main_speech() is not None:
                    # Some live turns require the whole validated JSON. A fast
                    # HTTP 200 alone is not progress and must not reset the wait.
                    limit = min(self.timeout, self.LIVE_RESPONSE_S)
                    def check_response():
                        if monotonic() - started >= limit:
                            raise self._timeout('live_response', timeout=limit)
                    payload.check_progress = check_response
            live_timeout = (
                max(self.timeout, self.LIVE_FIRST_TEXT_S)
                if self.service['protocol'] != 'mlx' and purpose in {'voice_jev_entry', 'voice_jev_handoff', 'voice_jev_reply'}
                else None
            )
            with self._local_slot(purpose) as queue_ms:
                if live_timeout is not None:
                    payload.open_timeout = live_timeout
                with self._open(payload) as response:
                    result = (self._collect_background_response(response, note_first_text, archive_endpoint=archive_endpoint)
                              if stream else json.load(response))
                    body_ready_ms = round((monotonic()-started)*1000, 1)
                    usage = result.get('usageMetadata') or result.get('usage') or {}
                finish = ((result.get('candidates') or [{}])[0].get('finishReason') if self.service['protocol']=='gemini'
                          else (result.get('choices') or [{}])[0].get('finish_reason'))
                # JSON repair could turn the first few edits into a valid but incomplete scene update.
                if (finish == 'length' and self.service['protocol'] == 'mlx'
                        and (purpose or self.route) in {'write_zone', 'voice_jev_scene'}):
                    raise RuntimeError('写场输出达到长度上限，内容被截断')
                if (finish == 'length' and self.service['protocol'] == 'mlx'
                        and (purpose or self.route) == 'introspection'
                        and isinstance(response_format, dict)):
                    raise RuntimeError('自省结构化输出达到长度上限，内容被截断')
                text = self._text(result)
                if not text:
                    raise RuntimeError('模型未返回正文，可能被拦截或输出被截断')
        except ReviewDeferred:
            raise
        except BaseException as exc:
            phase = 'response_body' if response is not None else 'connection_or_headers'
            if isinstance(exc, LocalQueueBusy):
                if response is not None and archive_endpoint:
                    # The HTTP request was already admitted. Preserve the real
                    # queue delay and partial first-text timing when yielding.
                    phase = 'local_stream_preempted'
                else:
                    phase, queue_ms = 'local_queue', exc.elapsed_ms
            from jshi.subject.cancellation import TurnCancelled
            error = 'cancelled' if isinstance(exc, TurnCancelled) else type(exc).__name__
            self._log(started, response, purpose=purpose, stream=stream, error=error, usage=usage, finish_reason=finish,
                      error_phase=getattr(exc, 'phase', phase), queue_ms=queue_ms, response_format=response_format,
                      failed_transport=getattr(exc, 'transport', None), first_text_ms=first_text_ms, body_ready_ms=body_ready_ms,
                      failure=exc)
            if isinstance(exc, TimeoutError):
                raise self._timeout(phase) from exc
            raise
        self._log(started, response, purpose=purpose, stream=stream, queue_ms=queue_ms,
                  usage=usage, finish_reason=finish, timings=result.get('timings'), response_format=response_format,
                  first_text_ms=first_text_ms, body_ready_ms=body_ready_ms)
        if not response_format and not text.lstrip().startswith(('{', '[')):
            from jshi.simplified import simplify_text
            text = simplify_text(text)
        return ModelResponse(text=text,model=self.name,metadata={'usage':usage,'service':self.service['label'],
            'finish_reason': finish, 'response_format': response_format})

    def _messages(self, request):
        system = build_system(request, model_name=self.name)
        content = model_user_content(request, build_user(request))
        if (self.service or {}).get('protocol') != 'mlx':
            system, content = _relocate_dynamic_tail(system, content)
        return [{'role': 'system', 'content': system}, {'role': 'user', 'content': content}]

    def _generation_options(self, request):
        answer_tokens = getattr(request, 'max_output_tokens', None)
        schema = getattr(request, 'output_schema', None)
        if self.service['protocol'] == 'mlx' and schema:
            from .schema_check import mlx_schema
            schema = mlx_schema(schema)
            opts = {'response_format': {'type': 'json_schema', 'json_schema': {
                'name': request.purpose, 'strict': True, 'schema': schema}}}
            if answer_tokens:
                opts['answer_tokens'] = answer_tokens
            return opts
        if deepseek_json_output(request, self.name) and self.service['protocol'] != 'gemini':
            return {'response_format': 'json_object',
                    'max_tokens': self.max_tokens or (8192 if request.purpose.startswith('voice_jev') else None)}
        if self.service['protocol'] == 'mlx' and answer_tokens:
            return {'answer_tokens': answer_tokens}
        return {}

    def generate(self, request):
        if getattr(request, 'light_finalize', False):
            from dataclasses import replace
            effort = 'low' if self.service['protocol'] == 'gemini' else 'off'
            return ProviderModel(self.service, self.name, effort, self.max_tokens, self.timeout, self.route).generate(
                replace(request, light_finalize=False))
        model = self._for_request(request)
        if model is not self:
            return model.generate(request)
        return self.chat(self._messages(request), purpose=request.purpose, **self._generation_options(request))

    def generate_stream(self, request):
        model = self._for_request(request)
        if model is not self:
            yield from model.generate_stream(request)
            return
        options = self._generation_options(request)
        timings = None
        first_text_ms = None
        last_text_at = None
        started, response, usage, error, queue_ms = monotonic(), None, None, None, None
        phase = None
        failed_transport = None
        failure = None
        finish = None
        done = False
        deferred = False
        gemini = self.service['protocol'] == 'gemini'
        try:
            payload = self._payload(self._messages(request),stream=True, **options)
            from jshi.voice.speech_stream import current_main_speech
            live = request.purpose == 'subject_activity' and current_main_speech() is not None
            if live:
                # The HTTP owner checks this even during a blocking read. SSE
                # comments and reasoning deltas must not renew the first-text budget.
                limit = self.timeout if self.service['protocol'] == 'mlx' else min(self.timeout, self.LIVE_FIRST_TEXT_S)
                deadline = started + limit
                stall_timeout = getattr(self, 'body_stall_timeout', self.LIVE_BODY_STALL_TIMEOUT_S)
                def check_progress():
                    now = monotonic()
                    if first_text_ms is None:
                        if now >= deadline:
                            raise self._timeout('first_text', timeout=limit)
                    elif last_text_at is not None and now - last_text_at >= stall_timeout:
                        raise self._timeout('body_stall', timeout=stall_timeout)
                payload.check_progress = check_progress
            live_open_timeout = (
                max(self.timeout, self.LIVE_FIRST_TEXT_S)
                if request.purpose in {'voice_jev_entry', 'voice_jev_handoff', 'voice_jev_reply'}
                and self.service['protocol'] != 'mlx'
                else None
            )
            if live_open_timeout is not None:
                payload.open_timeout = live_open_timeout
            with self._local_slot(request.purpose) as queue_ms, self._open(payload) as response:
                for line in response:
                    line = line.decode('utf8').strip()
                    if not line.startswith('data:'): continue
                    data = line[5:].strip()
                    if data == '[DONE]':
                        done = True
                        break
                    event = json.loads(data)
                    if event.get('error'):
                        raise RuntimeError('模型流返回错误事件')
                    timings = event.get('timings') or timings
                    usage = event.get('usageMetadata') or event.get('usage') or usage
                    if gemini:
                        choice = (event.get('candidates') or [{}])[0]
                        finish = choice.get('finishReason') or finish
                        text = self._text(event)
                    else:
                        choice = (event.get('choices') or [{}])[0]
                        finish = choice.get('finish_reason') or finish
                        text = (choice.get('delta') or {}).get('content', '')
                    if text:
                        if first_text_ms is None and (not live or text.strip()):
                            now = monotonic()
                            first_text_ms = round((now-started)*1000, 1)
                            last_text_at = now
                        elif first_text_ms is not None and (not live or text.strip()):
                            last_text_at = monotonic()
                        yield text
                    if finish and finish != ('STOP' if gemini else 'stop'):
                        raise RuntimeError('模型生成被截断或中止')
                if not done and not (gemini and finish == 'STOP'):
                    raise RuntimeError('模型流提前结束，未收到完成标记')
                if first_text_ms is None:
                    raise RuntimeError('模型未返回正文')
        except ReviewDeferred:
            deferred = True
            raise
        except BaseException as exc:
            from jshi.subject.cancellation import TurnCancelled
            error = 'cancelled' if isinstance(exc, (GeneratorExit, TurnCancelled)) else type(exc).__name__
            phase = getattr(exc, 'phase', 'response_body' if response is not None else 'connection_or_headers')
            failure = exc
            failed_transport = getattr(exc, 'transport', None)
            if isinstance(exc, LocalQueueBusy):
                phase, queue_ms = 'local_queue', exc.elapsed_ms
            if isinstance(exc, TimeoutError):
                raise self._timeout('response_body' if response is not None else 'connection_or_headers') from exc
            raise
        finally:
            if not deferred:
                self._log(started, response, purpose=request.purpose, stream=True, usage=usage, timings=timings, error=error, first_text_ms=first_text_ms, queue_ms=queue_ms, response_format=options.get('response_format'),
                          error_phase=phase if error != 'cancelled' else None, failed_transport=failed_transport,
                          finish_reason=finish, failure=failure)


def _model_name(model):
    return str(getattr(model, 'name', None) or type(model).__name__)


def is_lite_model(model):
    """Gemini flash-lite (and test stubs named *lite*) used as JEV slow fallback."""
    name = _model_name(model).lower()
    return 'flash-lite' in name or name.endswith('-lite') or name == 'lite'


class _TimeoutBound:
    """Delegate generate while advertising a capped HTTP timeout (stubs + ProviderModel)."""

    def __init__(self, model, timeout):
        self._model = model
        self.timeout = float(timeout)

    def __getattr__(self, name):
        return getattr(self._model, name)

    def generate(self, request):
        model = self._model
        if isinstance(model, ProviderModel):
            return model._with_timeout(self.timeout).generate(request)
        previous = getattr(model, 'timeout', None)
        if previous is not None:
            model.timeout = self.timeout
            try:
                return model.generate(request)
            finally:
                model.timeout = previous
        return model.generate(request)

    def generate_stream(self, request):
        model = self._model
        if isinstance(model, ProviderModel):
            yield from model._with_timeout(self.timeout).generate_stream(request)
            return
        previous = getattr(model, 'timeout', None)
        if previous is not None:
            model.timeout = self.timeout
            try:
                yield from model.generate_stream(request)
            finally:
                model.timeout = previous
            return
        yield from model.generate_stream(request)


def _cap_model_timeout(model, remaining_s):
    """Bound one model HTTP wait by remaining (or reserved) gate budget."""
    if remaining_s <= 0:
        raise ProviderFailure(408, True, 'JEV gate', 'wall-clock budget exhausted')
    timeout = getattr(model, 'timeout', None)
    if timeout is None:
        return model
    capped = min(float(timeout), float(remaining_s))
    if capped <= 0:
        raise ProviderFailure(408, True, 'JEV gate', 'wall-clock budget exhausted')
    if isinstance(model, ProviderModel):
        return model._with_timeout(capped)
    return _TimeoutBound(model, capped)


class RoutedModel:
    """Swap an immutable chain. A started request keeps its original chain."""
    def __init__(self, initial, on_paid=None, on_status=None):
        self.chain = (initial,)
        self.lock = RLock()
        self.last = {}
        self.on_paid = on_paid
        self.on_status = on_status

    @property
    def name(self): return getattr(self.chain[0],'name',type(self.chain[0]).__name__)

    def replace(self, chain):
        with self.lock: self.chain = tuple(chain)

    def _snapshot(self):
        with self.lock: return self.chain

    @staticmethod
    def _fallback_reason(exc):
        if isinstance(exc, ProviderFailure):
            status = getattr(exc, 'status', None)
            if status == 408: return 'timeout'
            if status == 429: return '429'
            if status is not None: return str(status)
            msg = str(exc)
            if '超时' in msg or '408' in msg: return 'timeout'
            if '429' in msg or '额度' in msg: return '429'
        if isinstance(exc, (TimeoutError, URLError)):
            return 'timeout'
        if getattr(exc, 'code', None) == 408:
            return 'timeout'
        return type(exc).__name__

    @classmethod
    def _is_timeout(cls, exc):
        return cls._fallback_reason(exc) == 'timeout'

    @contextmanager
    def _observe(self, model, request=None):
        call_id, started = uuid4().hex, monotonic()
        purpose = getattr(request, 'purpose', '')
        if purpose == 'subject_activity':
            refs = [item['input_id'] for item in getattr(request, 'input_items', ()) if item.get('input_id')]
        elif purpose in {'voice_jev', 'voice_jev_entry', 'voice_jev_identity', 'voice_jev_reply', 'voice_jev_handoff'}:
            refs = getattr(request, 'capability_refs', ())
        else:
            refs = ()
        input_ids = list(dict.fromkeys(refs))
        def emit(state):
            if self.on_status:
                try:
                    self.on_status({'call_id': call_id, 'state': state, 'input_ids': input_ids,
                        'model': getattr(model, 'name', type(model).__name__),
                        'elapsed_ms': round((monotonic()-started)*1000)})
                except Exception:
                    pass  # UI observation must not alter model execution.
        from jshi.subject.cancellation import TurnCancelled
        emit('calling')
        try:
            yield
        except ReviewDeferred:
            emit('deferred')
            raise
        except (GeneratorExit, TurnCancelled):
            emit('cancelled')
            raise
        except BaseException:
            emit('failed')
            raise
        else:
            emit('completed')

    def _notify_paid(self, model):
        name = getattr(model, 'name', type(model).__name__)
        if (getattr(model, 'service', {}).get('paid') or name.startswith('deepseek')) and self.on_paid:
            self.on_paid(name)

    @contextmanager
    def _attempt(self, model, request=None):
        with self._observe(model, request):
            if _review_budget.get() is None or not isinstance(model, ProviderModel):
                self._notify_paid(model)
                yield
                return
            # Route selection can still be deferred. Bind the notice to this
            # attempt's dispatch, even when the provider copies itself for L3.
            token = _review_notice.set(lambda: self._notify_paid(model))
            try:
                yield
            finally:
                _review_notice.reset(token)

    def _note(self, model, index, *, degraded=False, fallback_reason='', failed=()):
        name=getattr(model,'name',type(model).__name__)
        with self.lock:
            self.last = {
                'model': name,
                'service': getattr(model,'service',{}).get('label','原配置'),
                'fallback': bool(index) or degraded,
                'degraded': bool(degraded or index),
                'fallback_reason': fallback_reason or '',
                'failed': list(failed),
            }

    def _retryable(self, exc):
        return isinstance(exc,ProviderFailure) and exc.retryable or isinstance(exc,(TimeoutError,ConnectionError,URLError,ImageInputUnsupported))

    def chat(self, messages, max_tokens=None, *, response_format=None, purpose=''):
        chain = self._snapshot()
        failed = []
        for index, model in enumerate(chain):
            try:
                with self._attempt(model):
                    options = {'response_format': response_format} if response_format else {}
                    if purpose and isinstance(model, ProviderModel):
                        options['purpose'] = purpose
                    result = model.chat(messages,max_tokens=max_tokens, **options)
                reason = failed[0]['reason'] if failed else ''
                self._note(model, index, degraded=bool(failed), fallback_reason=reason, failed=failed)
                return result
            except ReviewDeferred:
                raise
            except Exception as exc:
                failed.append({'model': getattr(model,'name',type(model).__name__), 'reason': self._fallback_reason(exc)})
                if index+1==len(chain) or not self._retryable(exc):
                    self._note(model, index, degraded=bool(failed), fallback_reason=self._fallback_reason(exc), failed=failed)
                    raise

    def generate(self, request):
        chain = self._snapshot()
        failed = []
        for index, model in enumerate(chain):
            try:
                with self._attempt(model, request):
                    result = model.generate(request)
                reason = failed[0]['reason'] if failed else ''
                self._note(model, index, degraded=bool(failed), fallback_reason=reason, failed=failed)
                return result
            except ReviewDeferred:
                raise
            except Exception as exc:
                failed.append({'model': getattr(model,'name',type(model).__name__), 'reason': self._fallback_reason(exc)})
                if index+1==len(chain) or not self._retryable(exc):
                    self._note(model, index, degraded=bool(failed), fallback_reason=self._fallback_reason(exc), failed=failed)
                    raise

    def generate_stream(self, request):
        chain = self._snapshot()
        failed = []
        for index, model in enumerate(chain):
            emitted = False
            try:
                with self._attempt(model, request):
                    if hasattr(model,'generate_stream'): chunks = model.generate_stream(request)
                    else: chunks = (model.generate(request).text,)
                    for chunk in chunks:
                        if chunk:
                            emitted = True
                            yield chunk
                    if not emitted: raise RuntimeError('模型未返回正文')
                reason = failed[0]['reason'] if failed else ''
                self._note(model, index, degraded=bool(failed), fallback_reason=reason, failed=failed)
                return
            except ReviewDeferred:
                raise
            except Exception as exc:
                # Never splice two providers into the same partly delivered answer.
                failed.append({'model': getattr(model,'name',type(model).__name__), 'reason': self._fallback_reason(exc)})
                if emitted or index+1==len(chain) or not self._retryable(exc):
                    self._note(model, index, degraded=bool(failed), fallback_reason=self._fallback_reason(exc), failed=failed)
                    raise
