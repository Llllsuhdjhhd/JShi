"""Start the offline MLX server and prefill selected system prefixes."""
import argparse
from dataclasses import replace
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
from time import monotonic, sleep
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, build_opener

from jshi.app.model_settings import load_model_settings, saved_profiles
from jshi.app.talk_session import load_session
from jshi.core import SubjectState
from jshi.models.base import ModelRequest, EchoModel
from jshi.models.routing import ProviderModel
from jshi.skill.cognition import CognitionSkill
from jshi.skill.zone import WriteZoneSkill
from jshi.style.zone import ZoneStore
from jshi.subject.initiative import instruction as initiative_instruction
from jshi.voice.jev_prompts import SCENE_INSTRUCTION, SPLIT_HANDOFF_INSTRUCTION
from jshi.voice.jev_serial import combined_instruction, split_instruction
from jshi.vision.config import brief_deployment, mlx_deployment
from jshi.style.packs import AQIU, SMITH, SUXIPO, WOOD, StylePackStore, reply_instruction_for, reply_schema_for, write_instruction_for, zone_chars_for


PREFIX_LABELS = {'wood': '木头主认知', 'smith-l3': '斯密斯短对话', 'initiative': '现场主动主认知',
                 'suxipo': '苏西坡主认知', 'aqiu': '阿丘主认知', 'fast-combined': '快思考合并模式',
                 'fast-entry': '快思考判断', 'fast-handoff': '快思考交接', 'smith-l1': '斯密斯完整主认知',
                 'wood-write': '木头写场', 'smith-write': '斯密斯写场',
                 'interaction-write': '交往片场写场', 'suxipo-write': '苏西坡写场', 'aqiu-write': '阿丘写场'}


def configured_prefixes(data_dir, subject_id=None):
    """Only select text prefixes for this MLX server's preferred application routes."""
    path = data_dir / 'model_settings.local.json'
    model, _ = mlx_deployment()
    saved = load_model_settings(path, model)
    profiles = saved_profiles(saved, ('voice_jev', 'cognition', 'write_zone'), default_local_vision=False)

    def local(name):
        choices = profiles.get(name, {}).get('choices', [])
        return bool(choices and choices[0].get('service') == 'mlx')

    names = []
    mode = saved.get('jev_mode', os.getenv('JSHI_JEV_MODE', 'split'))
    if local('voice_jev'):
        if mode in ('split', 'serial'):
            names.extend(('fast-entry', 'fast-handoff'))
        elif mode == 'combined':
            names.append('fast-combined')
    if local('voice_jev_scene'):
        names.append('interaction-write')

    subject_id = subject_id or load_session(data_dir).get('subject_id')
    if local('cognition'):
        names.append('initiative')
    if subject_id and (local('write_zone') or local('cognition')):
        pack = StylePackStore(data_dir / 'style_pack.json').get(subject_id)
        if local('cognition'):
            names.extend(('smith-l3', 'smith-l1') if pack == SMITH else (pack,))
        if local('write_zone') and (pack == WOOD or not ZoneStore(data_dir / 'zone.json').empty(subject_id)):
            names.append(pack + '-write')
    return names


def warm_prefixes(names):
    req = ModelRequest('subject_activity', '', SubjectState('', '', ''))
    skill = CognitionSkill(EchoModel())

    def cognition(pack, level=1):
        request = replace(req, persona_instruction=reply_instruction_for(
            pack, prompt_level=level, zone_chars=zone_chars_for(pack)),
            persona_schema=reply_schema_for(pack, prompt_level=level))
        return skill.system_extra(request).strip()

    def writer(pack):
        variants = [write_instruction_for(pack, has_fixed_intro=fixed).partition('{zone_chars}')[0]
                    for fixed in (False, True)]
        return os.path.commonprefix(variants).strip()

    prefixes = {
        'wood': lambda: skill.instruction.partition('{values}')[0].strip(),
        'smith-l3': lambda: cognition(SMITH, 3),
        'initiative': lambda: initiative_instruction(req).strip(),
        'suxipo': lambda: cognition(SUXIPO),
        'aqiu': lambda: cognition(AQIU),
        'fast-combined': combined_instruction,
        'fast-entry': split_instruction,
        'fast-handoff': lambda: SPLIT_HANDOFF_INSTRUCTION,
        'smith-l1': lambda: cognition(SMITH),
        'interaction-write': lambda: SCENE_INSTRUCTION,
        'wood-write': lambda: WriteZoneSkill.instruction.partition('{active_zone_chars}')[0].strip(),
        'smith-write': lambda: writer(SMITH),
        'suxipo-write': lambda: writer(SUXIPO),
        'aqiu-write': lambda: writer(AQIU),
    }
    return [(name, prefixes[name]()) for name in dict.fromkeys(names)]


def _stop(child):
    if child is None or child.poll() is not None:
        return
    child.terminate()
    try:
        child.wait(timeout=10)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait()


def _serve(root, url, model_name, env):
    return subprocess.Popen([str(root/'venv/bin/mlx_vlm.server'), '--host', url.hostname,
                             '--port', str(url.port), '--model', model_name], env=env)


def _healthy(url, model_name, http):
    try:
        with http.open(f'{url.scheme}://{url.netloc}/health', timeout=2) as response:
            health = json.load(response)
    except (OSError, URLError, ValueError):
        return False
    return bool(health.get('model_ready') and health.get('loaded_model') == model_name)


def _ready(child, url, model_name, http, started, label):
    while child.poll() is None:
        if monotonic()-started > 120:
            raise TimeoutError(f'{label}启动超时')
        try:
            with http.open(f'{url.scheme}://{url.netloc}/health', timeout=2) as response:
                health = json.load(response)
        except (OSError, URLError):
            sleep(.25)
            continue
        if health.get('preload_failures'):
            raise RuntimeError(f'{label}模型加载失败')
        if health.get('model_ready') and health.get('loaded_model') == model_name:
            return True
        sleep(.25)
    return False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data-dir', type=Path, help='读取本次匠石运行目录的模型设置与人格')
    parser.add_argument('--subject-id', help='默认使用上次交互的主体')
    parser.add_argument('--warm-prefixes', nargs='*', choices=PREFIX_LABELS,
                        help='从当前本机用途里仅预热列出的前缀；不填名称时跳过预热')
    args = parser.parse_args()
    child_environment = os.environ.copy()
    from jshi.app.cli import _load_local_env
    _load_local_env()
    root = Path(os.environ.get('JSHI_LOCAL_AI_DIR', '~/local-ai')).expanduser()
    model_name, endpoint = mlx_deployment()
    url = urlsplit(endpoint)
    brief = brief_deployment()
    base = dict(child_environment, HF_HOME=str(root/'hf'), HF_HUB_OFFLINE='1', TRANSFORMERS_OFFLINE='1')
    env = dict(base, APC_ENABLED='1', APC_DISK_ENABLED='0', APC_CHECKPOINT_INTERVAL_TOKENS='512',
               APC_CHECKPOINT_ENTRIES='32', APC_MEMORY_MAX_GB='3')
    from jshi.core.data_space import default_root
    data_dir = args.data_dir or Path(os.getenv('JSHI_DATA_DIR') or default_root())
    names = configured_prefixes(data_dir, args.subject_id)
    if args.warm_prefixes is not None:
        names = [name for name in args.warm_prefixes if name in names]
    started = monotonic()
    child = None
    brief_child = None
    def stop(signum, frame):
        raise SystemExit(128 + signum)
    signal.signal(signal.SIGTERM, stop)
    try:
        http = build_opener(ProxyHandler({}))
        child = _serve(root, url, model_name, env)
        if brief:
            brief_name, brief_endpoint = brief
            brief_url = urlsplit(brief_endpoint)
            if _healthy(brief_url, brief_name, http):
                print(f'快看服务已在运行 {brief_name} {brief_endpoint}', flush=True)
            else:
                brief_child = _serve(root, brief_url, brief_name, dict(base, APC_ENABLED='0'))
        if not _ready(child, url, model_name, http, started, 'MLX'):
            return child.returncode
        if brief_child is not None and not _ready(brief_child, brief_url, brief_name, http, started, '快看'):
            return brief_child.returncode
        ready = monotonic()
        model = ProviderModel({'label':'本机 MLX', 'protocol':'mlx',
                               'endpoint':endpoint}, model_name, 'off', timeout=60)
        # Qwen's chat template requires a user turn. Discard the warmup token.
        print(f'MLX 服务就绪 {ready-started:.2f}s', flush=True)
        if brief_child is not None:
            print(f'快看服务就绪 {brief_name} {brief_endpoint}', flush=True)
        warmed = set()
        for name, prefix in warm_prefixes(names):
            if prefix in warmed:
                print(f'{PREFIX_LABELS[name]}使用已预热的相同前缀', flush=True)
                continue
            began = monotonic()
            request = model._payload([{'role':'system','content':prefix},
                                      {'role':'user','content':'。'}], max_tokens=1)
            with http.open(request, timeout=60) as response:
                usage = json.load(response)['usage']
            warmed.add(prefix)
            print(f'{PREFIX_LABELS[name]}预加载 {monotonic()-began:.2f}s，输入 {usage["prompt_tokens"]} tokens', flush=True)
        return child.wait()
    finally:
        _stop(brief_child)
        _stop(child)


if __name__ == '__main__':
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
