"""Local model settings. No credentials in public responses or tracked files."""
import asyncio
import json
import os
import re
import threading
from pathlib import Path
from threading import RLock
from time import monotonic
from urllib.parse import urlsplit

from jshi.core.skillconfig import SkillConfigStore
from jshi.models.base import ModelResponse
from jshi.models.routing import MLX_FIELD_ROUTES, MLX_FIELD_THINKING_TOKENS, ProviderModel, RoutedModel
from jshi.vision.config import BRIEF_MLX_MODEL, MLX_MODEL, mlx_deployment

LABELS = {'cognition':'慢思考作答','voice_jev':'快思考作答','write_zone':'慢思考写场','voice_jev_scene':'快思考写场',
          'introspection':'自省','vision':'慢看','tool_plan':'工具规划','tool_wrap':'工具结果整理','memory':'记忆整理与人物经验'}
MODELS = {'openai':['gpt-4','gpt-4o'], 'mlx':[MLX_MODEL], 'deepseek':['deepseek-v4-flash','deepseek-v4-pro'],
          'qwen':['qwen3.5-flash','qwen3.5-flash-2026-02-23'],
          # Hot path prefers gemini-3-flash-preview (empirically ~1s); flash-lite is slow/fallback only.
          'gemini':['gemini-3-flash-preview','gemini-3.6-flash','gemini-3.8-flash','gemini-3.5-flash','gemini-3.1-flash-lite'],
          'openrouter':['nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free'],
          'cloudflare':['@cf/meta/llama-4-scout-17b-16e-instruct','@cf/mistralai/mistral-small-3.1-24b-instruct']}
# When preferred hot models time out / 429, fall through to these with a longer
# budget so the answer is a degraded success instead of a null prediction.
# Slow/degraded fallbacks only (never preferred hot). Order when chained:
# preview-first → flash-lite → qwen3.5-flash → DeepSeek last.
# Only models listed in MODELS above; no orphan names (e.g. gemini-3.5-flash-lite).
SLOW_FALLBACK_MODELS = frozenset({
    'gemini-3.1-flash-lite',
    'qwen3.5-flash',
    'qwen3.5-flash-2026-02-23',
})
DEGRADED_TIMEOUT_S = 25.0
# Main cognition may reason and assemble a tool request before returning JSON.
# This is a socket inactivity limit, not a delay or an end-to-end deadline.
COGNITION_TIMEOUT_S = 45.0
# Speech-start events arrive many times per minute; one connection check per interval is enough.
PREWARM_INTERVAL_S = 5.0


def saved_profiles(saved, routes, *, default_local_vision):
    profiles = dict(saved.get('profiles', {}))
    default = saved.get('global_profile')
    if default:
        for name in routes:
            if name != 'voice_jev_scene' and (name != 'vision' or not default_local_vision):
                profiles.setdefault(name, default)
    return profiles


def load_model_settings(path, mlx_model):
    if not path.is_file():
        return {}
    saved = json.loads(path.read_text(encoding='utf-8'))
    # Local choices point to the managed server, which loads one configured model.
    for profile in [saved.get('global_profile'), *saved.get('profiles', {}).values()]:
        for choice in (profile or {}).get('choices', []):
            if choice.get('service') == 'mlx':
                choice['model'] = mlx_model
    return saved


def effort_options(service, model, purpose=None):
    if service == 'mlx':
        options = {'off':'关闭思考'}
        if purpose in MLX_FIELD_ROUTES:
            options.update({level: f'限量思考（最多 {budget} tokens）'
                            for level, budget in MLX_FIELD_THINKING_TOKENS.items()})
        return options
    if service == 'deepseek':
        return {'off':'不思考', 'low':'低（low）', 'high':'高（high）', 'max':'最高（max）'}
    if service == 'qwen':
        return {'off':'关闭思考', 'low':'预算 512 tokens', 'high':'预算 8192 tokens'}
    if service == 'gemini':
        levels = {'minimal':'最低（minimal）','low':'低（low）','medium':'中（medium）','high':'高（high）'}
        if model == 'gemini-3.8-flash': levels.pop('minimal')
        return levels
    return {'off':'服务默认（未配置思考参数）'}


class ModelSettings:
    def __init__(self, root, process, jev, on_paid=None, on_status=None):
        self.path = Path(root)/'model_settings.local.json'
        self.mlx_model, mlx_endpoint = mlx_deployment()
        from jshi.models.call_log import configure
        configure(Path(root)/'model_calls.jsonl')
        self.lock = RLock()
        self.prewarmed_at = float('-inf')
        self.jev = jev
        from jshi.decision import decision_service
        self.decision = decision_service(process)
        self.jev_mode = getattr(jev, 'mode', 'split')
        self.routes = {}
        for name, port in [('cognition',process.cognition),('write_zone',process.write_zone)]:
            if hasattr(port,'_skill'):
                route = RoutedModel(port._skill._model)
                port._skill._model = route
                self.routes[name] = route
        if jev is not None and jev.model is not None:
            self.routes['voice_jev'] = RoutedModel(jev.model)
            jev.model = self.routes['voice_jev']
        from jshi.voice.jev_scene import scene_model_for
        scene_model = scene_model_for(process, jev)
        if scene_model is not None:
            self.routes['voice_jev_scene'] = RoutedModel(scene_model)
            process.interaction_scene_model = self.routes['voice_jev_scene']
        tools=getattr(process,'tool_service',None)
        for name,skill in [('tool_plan',getattr(getattr(tools,'planner',None),'skill',None)),
                           ('tool_wrap',getattr(tools,'wrap_skill',None))]:
            if skill is not None and hasattr(skill,'_model'):
                self.routes[name]=RoutedModel(skill._model)
                skill._model=self.routes[name]
        reflection = getattr(process,'reflection_executor',None)
        if reflection is not None and getattr(reflection,'model',None) is not None:
            self.routes['introspection'] = RoutedModel(reflection.model)
            reflection.model = self.routes['introspection']
        visual = getattr(process,'vision',None)
        self.vision_timeout = getattr(getattr(visual, 'config', None), 'timeout_seconds', 45)
        if visual and hasattr(visual.model,'transport'):
            original = visual.model.transport
            class OriginalVision:
                name = visual.config.model
                def chat(self, messages, max_tokens=None, *, response_format=None):
                    payload={'model':self.name,'messages':messages,'max_tokens':max_tokens or 1200,'stream':False}
                    if response_format:
                        payload['response_format'] = response_format if isinstance(response_format, dict) else {'type': response_format}
                    result=original(payload)
                    choice = result['choices'][0]
                    return ModelResponse(text=choice['message']['content'],model=self.name,
                                         metadata={'finish_reason': choice.get('finish_reason')})
            initial = OriginalVision()
            if getattr(visual.config, 'local_mlx', False):
                initial = ProviderModel({'protocol':'mlx','label':'本机 MLX','endpoint':visual.config.endpoint},
                                        visual.config.model, 'off', timeout=visual.config.timeout_seconds, route='vision')
            vision_route = RoutedModel(initial)
            visual.model.route = vision_route
            self.routes['vision'] = vision_route
            def send(payload):
                fmt = payload.get('response_format', {})
                options = {'response_format': fmt if 'json_schema' in fmt else fmt['type']} if fmt else {}
                result=vision_route.chat(payload['messages'],payload.get('max_tokens'), **options)
                return {'model':result.model, 'choices':[{'message':{'content':result.text},
                                                         'finish_reason':(result.metadata or {}).get('finish_reason')}]}
            visual.model.transport=send
        # Memory services share this provider object; route its complete method
        # so existing JSON parsing and all retained service references stay intact.
        backend = getattr(getattr(process, 'memory', None), '_backend', None)
        seen = set()
        while backend is not None and id(backend) not in seen:
            seen.add(id(backend))
            pipeline = getattr(backend, '_pipeline', None)
            provider = getattr(pipeline, 'llm', None)
            if provider is not None and hasattr(provider, 'complete'):
                original_complete = provider.complete
                class OriginalMemory:
                    name = provider._get_model('default')
                    def chat(self, messages, max_tokens=None, *, response_format=None):
                        return ModelResponse(text=original_complete('default', messages,
                            json_output=response_format == 'json_object'), model=self.name)
                memory_route = RoutedModel(OriginalMemory())
                self.routes['memory'] = memory_route
                original_memory_chain = memory_route.chain
                def memory_complete(task_type, messages, *, temperature=None, model=None, json_output=False):
                    if memory_route.chain == original_memory_chain:
                        return original_complete(task_type, messages, temperature=temperature, model=model, json_output=json_output)
                    from rems.utils.simplified_text import LANGUAGE_RULE, simplify_text
                    from rems.llm.metrics import LLMInvocationMetrics
                    began = monotonic()
                    material = [*messages, {'role':'system','content':LANGUAGE_RULE}]
                    if json_output:
                        material.append({'role':'user','content':'只输出一个JSON对象。'})
                    result = memory_route.chat(material, response_format='json_object' if json_output else None)
                    provider._invocations.append(LLMInvocationMetrics(task_type=task_type, model=result.model,
                        latency_ms=(monotonic()-began)*1000, response_model=result.model))
                    return result.text if json_output else simplify_text(result.text)
                provider.complete = memory_complete
                break
            backend = getattr(backend, 'base', None) or getattr(backend, '_backend', None)
        self.originals = {name:route.chain for name,route in self.routes.items()}
        for name, route in self.routes.items():
            route.on_status = lambda event, name=name: on_status(dict(event, purpose=LABELS[name])) if on_status else None
            route.on_paid = lambda model, name=name: on_paid(LABELS[name],model) if on_paid else None
        self.services = {'openai':{'label':'OpenAI GPT','paid':True,'protocol':'chat',
            'endpoint':'https://api.openai.com/v1','api_key':os.getenv('OPENAI_API_KEY','')},
          'mlx':{'label':'本机 MLX', 'protocol':'mlx', 'endpoint':mlx_endpoint},
          'deepseek':{'label':'DeepSeek','paid':True,'protocol':'chat','thinking_supported':True,
            'endpoint':os.getenv('JSHI_API_DEEPSEEK_ENDPOINT') or os.getenv('JSHI_MODEL_ENDPOINT',''),
            'api_key':os.getenv('JSHI_API_DEEPSEEK_API_KEY') or os.getenv('JSHI_MODEL_API_KEY','')},
          'gemini':{'label':'Gemini网关','protocol':'gemini','endpoint':'','api_key':''},
          'qwen':{'label':'阿里云百炼 Qwen（可计费）','protocol':'chat','thinking_style':'qwen','paid':True,
              # Prefer explicit JSHI_* ; else DashScope env from dashscope.env (never hardcode key).
              'endpoint':(os.getenv('JSHI_API_QWEN_ENDPOINT') or os.getenv('DASHSCOPE_BASE_URL')
                          or 'https://dashscope.aliyuncs.com/compatible-mode/v1'),
              'api_key':os.getenv('JSHI_API_QWEN_API_KEY') or os.getenv('DASHSCOPE_API_KEY','')},
          'cloudflare':{'label':'Cloudflare Workers AI','protocol':'chat','endpoint':'','api_key':''},
          'openrouter':{'label':'OpenRouter免费','protocol':'chat','endpoint':'https://openrouter.ai/api/v1','api_key':''}}
        self.profiles = {}
        self.global_profile = None
        default_local_vision = 'vision' in self.routes and getattr(visual.config, 'local_mlx', False)
        self.dedicated_vision = (default_local_vision and visual.config.model == BRIEF_MLX_MODEL
                                 and visual.config.endpoint != mlx_endpoint)
        if self.path.exists():
            saved=load_model_settings(self.path, self.mlx_model)
            self.jev_mode = saved.get('jev_mode', self.jev_mode)
            if self.jev_mode not in {'split', 'combined', 'decision', 'legacy', 'serial'}:
                self.jev_mode = 'split'
            if self.jev is not None:
                self.jev.mode = self.jev_mode
            self.services.update({k:v for k,v in saved.get('services',{}).items() if k != 'mlx'})
            self.global_profile=saved.get('global_profile')
            self.profiles=saved_profiles(saved, self.routes, default_local_vision=default_local_vision)
            for name,profile in self.profiles.items():
                if name == 'vision' and self.dedicated_vision:
                    continue
                if name in self.routes: self.routes[name].replace(self._chain(profile,self.services,name))

        if not self.global_profile and not self.profiles and self.services['deepseek'].get('api_key') and self.services['deepseek'].get('endpoint'):
            self.global_profile={'choices':[{'service':'deepseek','model':'deepseek-v4-flash'}],'effort':'low'}
            for name in self.routes:
                if name in {'vision', 'voice_jev_scene'}:
                    continue
                self.profiles[name]=self.global_profile
                self.routes[name].replace(self._chain(self.global_profile,self.services,name))
        if (default_local_vision and (visual.config.model, visual.config.endpoint) == (self.mlx_model, mlx_endpoint)
                and 'vision' not in self.profiles):
            self.profiles['vision'] = {'choices':[{'service':'mlx','model':self.mlx_model}], 'effort':'off'}

    def public(self):
        with self.lock:
            store=SkillConfigStore()
            from jshi.app.cli import _skills_config_path
            path=_skills_config_path()
            if path: store.load_file(path)
            rows={}
            for name,route in self.routes.items():
                base=store.profile(name)
                effort='off' if base.thinking=='disabled' else base.reasoning_effort
                profile=self.profiles.get(name,{'choices':[], 'effort':effort})
                choice=(profile.get('choices') or [None])[0]
                if choice is None and self.global_profile:
                    choice=(self.global_profile.get('choices') or [None])[0]
                rows[name]={'label':LABELS[name],'current':route.name,'last':dict(route.last),
                    'profile':profile,
                    'inherited':name not in self.profiles or self.profiles[name]==self.global_profile,
                    'effective_effort':getattr(route.chain[0], 'effort', effort),
                    'effective_timeout_s':getattr(route.chain[0], 'timeout', None)}
                if choice:
                    rows[name]['efforts'] = effort_options(choice['service'], choice['model'], name)
                if name == 'vision' and self.dedicated_vision:
                    rows[name].update(inherited=False, dedicated=True, profile={
                        'choices':[{'service':'mlx','model':route.name}], 'effort':'off'})
                if name in MLX_FIELD_ROUTES:
                    rows[name]['mlx_efforts'] = effort_options('mlx', self.mlx_model, name)
            models = {**MODELS, 'mlx': [self.mlx_model]}
            services={k:{field:v for field,v in s.items() if field!='api_key'}|{'has_key':bool(s.get('api_key')),'models':models.get(k,[]),'efforts':{m:effort_options(k,m) for m in models.get(k,[])}} for k,s in self.services.items()}
            return {'rows':rows,'services':services,'global_profile':self.global_profile, 'jev_mode':self.jev_mode,
                    'decision': self.decision.public()}

    def _chain(self, profile, services, purpose=None):
        choices=profile.get('choices',[])
        if not isinstance(choices,list) or not 1<=len(choices)<=4: raise ValueError('请选择1至4个模型')
        effort=profile.get('effort','low')
        if effort not in {'off','minimal','low','medium','high','max'}: raise ValueError('思考强度无效')
        chain=[]
        for index,choice in enumerate(choices):
            service=services.get(choice.get('service'))
            model=str(choice.get('model','')).strip()
            if choice.get('service') == 'mlx' and model != self.mlx_model: raise ValueError('请选择本机服务当前配置的模型')
            if not service or (choice['service'] != 'mlx' and not service.get('api_key')) or not service.get('endpoint'): raise ValueError('请先配置服务地址和密钥')
            if not model or len(model)>160 or not re.fullmatch(r'[\w@/.:+\-]+',model): raise ValueError('模型名称无效')
            if choice['service']=='deepseek' and index!=len(choices)-1: raise ValueError('付费DeepSeek必须排在最后')
            if choice['service']=='openrouter' and not model.endswith(':free'): raise ValueError('OpenRouter备用只允许选择:free模型')
            if service['protocol']=='gemini' and model.startswith('gemini-3') and (effort=='off' or model=='gemini-3.8-flash' and effort=='minimal'):
                raise ValueError('所选Gemini不支持该思考强度，请选轻量或充分')
            explicit = profile.get('effort_explicit', False)
            options = effort_options(choice['service'], model, purpose)
            selected = 'off' if choice['service'] == 'mlx' and not explicit else effort
            if explicit and effort not in options:
                raise ValueError('所选模型不支持此思考档位，请重新选择；支持：'+ '、'.join(options.values()))
            if choice['service']=='deepseek' and effort=='minimal':
                selected='off'  # Compatibility for historical profiles only; explicit saves reject this.
            # Entry judgment used to be non-thinking. Global model choice must
            # not turn it into a slow reasoning call on every utterance.
            if purpose=='voice_jev' and not profile.get('effort_explicit', False):
                selected=('low' if model=='gemini-3.8-flash' else 'minimal') if service['protocol']=='gemini' and model.startswith('gemini-3') else 'off'
            # Keep JEV's short wait independent of cognition's reasoning/JSON wait.
            # Existing slow fallback budgets still apply; background planning and
            # writes also need time to finish before their result can be read.
            hot = purpose in {None, 'cognition', 'voice_jev', 'vision'}
            if purpose == 'vision' and choice['service'] == 'mlx':
                timeout = self.vision_timeout
            elif not hot:
                timeout = 45.0
            elif index > 0 and model in SLOW_FALLBACK_MODELS:
                timeout = DEGRADED_TIMEOUT_S
            elif purpose == 'cognition':
                timeout = COGNITION_TIMEOUT_S
            else:
                timeout = ProviderModel.DEFAULT_TIMEOUT_S
            chain.append(ProviderModel(service, model, selected, timeout=timeout, route=purpose or ''))
        return chain

    def prewarm(self, names=('voice_jev', 'cognition')):
        """At speech onset, open TLS to the first model of each live route before its call needs it."""
        now = monotonic()
        with self.lock:
            if now - self.prewarmed_at < PREWARM_INTERVAL_S:
                return False
            self.prewarmed_at = now
            urls = {}
            for name in names:
                route = self.routes.get(name)
                model = route.chain[0] if route else None
                endpoint = getattr(model, 'service', {}).get('endpoint', '')
                if endpoint and getattr(model, 'service', {}).get('protocol') != 'mlx':
                    # Routes sharing a host may call at the same time; each needs its own connection.
                    host = urlsplit(endpoint).netloc
                    first, _, count = urls.get(host, (name, endpoint, 0))
                    urls[host] = (first, endpoint, count + 1)
        def work():
            from jshi.models.call_log import record
            from jshi.models.http_pool import prewarm
            for host, (name, endpoint, count) in urls.items():
                record({'kind': 'prewarm', 'route': name, 'host': host, 'count': count, **prewarm(endpoint, count=count)})
        if urls:
            threading.Thread(target=work, name='jshi-model-prewarm', daemon=True).start()
        return bool(urls)

    def save(self, data):
        with self.lock:
            mode = data.get('jev_mode', self.jev_mode)
            if mode not in {'split', 'combined', 'decision', 'legacy', 'serial'}:
                raise ValueError('快思考模式无效')
            services={k:dict(v) for k,v in self.services.items()}
            for name,raw in data.get('services',{}).items():
                if name not in MODELS: raise ValueError('未知服务')
                if name == 'mlx':
                    raise ValueError('本机 MLX 使用固定回环地址，无需配置密钥')
                base=services.get(name,{'label':{'gemini':'Gemini网关','openrouter':'OpenRouter免费','cloudflare':'Cloudflare Workers AI'}.get(name,name),
                    'protocol':'gemini' if name=='gemini' else 'chat','thinking_supported':name=='deepseek'})
                endpoint=str(raw.get('endpoint',base.get('endpoint',''))).strip()
                url=urlsplit(endpoint)
                if url.scheme!='https' or not url.netloc or url.username or url.password or url.query or url.fragment: raise ValueError('服务地址须为不含密钥的HTTPS地址')
                services[name]={**base,'endpoint':endpoint,'api_key':raw.get('api_key') or base.get('api_key','')}
            name=data.get('name')
            if name == 'vision' and self.dedicated_vision:
                raise ValueError('本次使用独立慢看，请在启动器的模型分工中切换。')
            profiles=dict(self.profiles)
            global_profile=self.global_profile
            chain=None
            if name:
                profile=data.get('profile',{})
                if name=='all':
                    if profile.get('choices'):
                        self._chain(profile,services)
                        previous_global=global_profile
                        global_profile=profile
                        profiles={n:(profiles[n] if n in profiles and profiles[n]!=previous_global else profile)
                                  for n in self.routes}
                    else:
                        if services['deepseek'].get('api_key') and services['deepseek'].get('endpoint'):
                            global_profile={'choices':[{'service':'deepseek','model':'deepseek-v4-flash'}],
                                            'effort':profile.get('effort','low')}
                            profiles={n:global_profile for n in self.routes}
                        else:
                            global_profile=None
                            profiles={}
                else:
                    if name not in self.routes: raise ValueError('此用途当前不可配置')
                    if profile.get('choices'): chain=self._chain(profile,services,name);profiles[name]=profile
                    else:
                        if global_profile:
                            profiles[name]=global_profile
                            chain=self._chain(global_profile,services,name)
                        else:
                            profiles.pop(name,None);chain=self.originals[name]
            # Changed credentials also replace affected chains for subsequent calls.
            if self.dedicated_vision:
                # Keep the user's normal vision profile intact across unrelated saves.
                if 'vision' in self.profiles:
                    profiles['vision'] = self.profiles['vision']
                else:
                    profiles.pop('vision', None)
            updates={n:self._chain(p,services,n) for n,p in profiles.items() if n in self.routes
                     and not (n == 'vision' and self.dedicated_vision)}
            if name=='all' and global_profile is None: updates=self.originals
            elif name and chain is not None: updates[name]=chain
            self.path.parent.mkdir(parents=True,exist_ok=True)
            temp=self.path.with_suffix('.tmp')
            temp.write_text(json.dumps({'services':services,'profiles':profiles,'global_profile':global_profile,'jev_mode':mode},ensure_ascii=False,indent=2),encoding='utf8')
            temp.replace(self.path)
            self.services,self.profiles=services,profiles
            self.global_profile=global_profile
            self.jev_mode = mode
            if self.jev is not None:
                self.jev.mode = mode
            for n,models in updates.items(): self.routes[n].replace(models)
            return self.public()

    def test(self, data):
        with self.lock: chain=self._chain(data['profile'],self.services)
        started=monotonic()
        # Only a fixed public sentence. Testing never saves or changes live routing.
        reply=chain[0].chat([{'role':'user','content':'Reply with OK only.'}],max_tokens=1024)
        return {'model':reply.model,'seconds':round(monotonic()-started,2),'text':reply.text[:160]}


def install_model_settings(app, process, jev, on_paid=None, on_status=None):
    from aiohttp import web
    settings=ModelSettings(process.repository.path.parent,process,jev,on_paid,on_status)
    process.model_settings = settings
    def same_origin(request):
        origin=request.headers.get('Origin')
        return origin==f'{request.scheme}://{request.host}' and request.headers.get('Sec-Fetch-Site')!='cross-site'
    async def read(request):
        if request.headers.get('Sec-Fetch-Site')=='cross-site': raise web.HTTPForbidden()
        return web.json_response(settings.public())
    async def change(request):
        if not same_origin(request): raise web.HTTPForbidden()
        try:
            data=await request.json()
            if request.path.endswith('/decision/test'):
                outcome = await settings.decision.test()
                result = {'status': outcome.status, 'model': outcome.model, 'elapsed_ms': outcome.elapsed_ms,
                          'reason': outcome.reason, 'answers': outcome.answers}
            elif request.path.endswith('/decision'):
                result = settings.decision.save(data)
            elif request.path.endswith('/test'): result=await asyncio.to_thread(settings.test,data)
            else: result=settings.save(data)
            return web.json_response(result)
        except (ValueError,KeyError,TypeError) as exc: return web.json_response({'error':str(exc)},status=400)
        except Exception:
            # Provider/transport errors may contain keys in URLs: don't expose them.
            return web.json_response({'error':'服务未成功返回，请检查连接、额度或模型可用性；当前配置未切换'},status=502)
    app.router.add_get('/model-settings',read)
    app.router.add_post('/model-settings',change)
    app.router.add_post('/model-settings/test',change)
    app.router.add_post('/model-settings/decision',change)
    app.router.add_post('/model-settings/decision/test',change)
    async def close_decision(app):
        await settings.decision.close()
    app.on_cleanup.append(close_decision)
    async def script(request): return web.FileResponse(Path(__file__).with_name('model_settings.js'), headers={'Cache-Control':'no-store'})
    app.router.add_get('/model_settings.js',script)
    return settings
