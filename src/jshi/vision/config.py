from dataclasses import dataclass
import os
from urllib.parse import urlsplit

MLX_MODEL = 'mlx-community/Qwen3.6-35B-A3B-4bit'
MLX_ENDPOINT = 'http://127.0.0.1:18765/v1'
BRIEF_MLX_MODEL = 'mlx-community/Qwen3-VL-4B-Instruct-4bit'
BRIEF_MLX_ENDPOINT = 'http://127.0.0.1:18767/v1'


def _local_v1(endpoint, error):
    url = urlsplit(endpoint)
    if (url.scheme != 'http' or url.hostname not in {'localhost', '127.0.0.1', '::1'} or
            not url.port or url.path != '/v1' or url.username or url.password or url.query or url.fragment):
        raise ValueError(error)
    return endpoint


def mlx_deployment():
    """One managed chat/vision server; per-purpose application routes choose its model."""
    model = os.getenv('JSHI_MLX_MODEL') or MLX_MODEL
    endpoint = _local_v1((os.getenv('JSHI_MLX_ENDPOINT') or MLX_ENDPOINT).rstrip('/'),
                         'JSHI_MLX_ENDPOINT 须为本机 HTTP 地址并包含端口和 /v1')
    return model, endpoint


def brief_deployment():
    """快看的本机服务。两项都未设置时用 4B；两项都留空则与慢看共用主视觉服务。"""
    model = os.getenv('JSHI_VISION_BRIEF_MODEL')
    endpoint = os.getenv('JSHI_VISION_BRIEF_ENDPOINT')
    if model is None and endpoint is None:
        return BRIEF_MLX_MODEL, BRIEF_MLX_ENDPOINT
    model = (model or '').strip()
    endpoint = (endpoint or '').strip().rstrip('/')
    if not model and not endpoint:
        return None
    if not model or not endpoint:
        raise ValueError('单独指定快看模型时，须同时提供模型名和本机端点')
    return model, _local_v1(endpoint, 'JSHI_VISION_BRIEF_ENDPOINT 须为本机 HTTP 地址并包含端口和 /v1')


@dataclass(frozen=True)
class VisionConfig:
    enabled: bool = False
    endpoint: str = MLX_ENDPOINT
    api_key: str = ""
    model: str = MLX_MODEL
    detector: str = "change"
    jev_images: bool = False
    jev_field_mode: str = "auto"  # auto follows jev_images; images/both opt into pixel input.
    cognition_images: bool = False  # Enable only for a main model accepting image input.
    weights: str = "yolo11n.pt"
    sample_seconds: float = 2.0
    processing_mode: str = "standard"
    video_history_samples: int = 5  # Zero disables continuous video retention.
    refresh_strategy: str = 'auto'
    local_refresh_seconds: float = 2.0
    static_person_refresh_seconds: float = 15.0
    static_empty_refresh_seconds: float = 45.0
    archive_seconds: float = 10
    cooldown_seconds: float = 15
    refresh_seconds: float = 300
    rolling_bytes: int = 256 * 1024 * 1024
    memory_bytes: int = 512 * 1024 * 1024
    retention_seconds: float = 86400
    overview_side: int = 512
    recall_photo_limit: int = 4
    main_image_bytes: int = 8 * 1024 * 1024
    recent_scene_seconds: int = 90
    main_scene_seconds: int = 30
    field_image_limit: int = 12
    field_pending_limit: int = 3
    field_text_chars: int = 900
    brief_enabled: bool = True
    brief_model: str = ""
    brief_endpoint: str = ""
    brief_deadline_seconds: float = 3.0
    five_frame_deadline_seconds: float = 1.9
    brief_text_chars: int = 900
    max_image_bytes: int = 8 * 1024 * 1024
    timeout_seconds: float = 45
    max_calls_per_hour: int = 120
    face_enabled: bool = False
    face_detector_model: str = ""
    face_recognizer_model: str = ""
    portrait_enabled: bool = True
    portrait_limit: int = 8
    face_identity_limit: int = 128
    face_match_threshold: float = .50
    face_match_gap: float = .08
    face_min_size: int = 64
    portrait_similarity_limit: float = .95
    cloud_enabled: bool = True
    fixed_room_review: bool = False
    archive_text_instance: str = ''
    archive_image_instance: str = ''

    def archive_config(self, instance):
        from dataclasses import replace
        if instance == 'mlx':
            model, endpoint = mlx_deployment()
        elif instance in ('brief', 'slow'):
            model = BRIEF_MLX_MODEL
            endpoint = BRIEF_MLX_ENDPOINT if instance == 'brief' else 'http://127.0.0.1:18768/v1'
        else:
            raise ValueError('未知的本地归档实例')
        return replace(self, model=model, endpoint=endpoint, api_key='',
                       archive_text_instance='', archive_image_instance='')

    def __post_init__(self):
        if self.processing_mode not in {'standard', 'five_frame'}:
            raise ValueError('vision processing mode must be standard or five_frame')
        if self.five_frame:
            from .sampling import CAMERA_INTERVAL
            object.__setattr__(self, 'sample_seconds', CAMERA_INTERVAL)
            object.__setattr__(self, 'detector', 'yolo')
            object.__setattr__(self, 'face_enabled', True)
            object.__setattr__(self, 'brief_enabled', True)
            if not self.face_detector_model or not self.face_recognizer_model:
                raise ValueError('五帧模式须配置 YuNet 与 SFace 权重')
        if self.video_history_samples not in range(11):
            raise ValueError("video_history_samples must be between 0 and 10")
        if self.brief_model or self.brief_endpoint:
            from .model import local_vision_endpoint
            if not self.brief_model.strip() or not local_vision_endpoint(self.brief_model, self.brief_endpoint):
                raise ValueError('单独指定视觉快背景模型时，须同时提供模型名和本机端点')
        if self.brief_text_chars < 1 or not 0 < self.brief_deadline_seconds < float('inf'):
            raise ValueError('invalid visual background budget')
        if not 0 < self.five_frame_deadline_seconds <= 2:
            raise ValueError('五帧背景时限须大于零且不超过两秒')
        if self.jev_field_mode not in {'auto', 'text', 'images', 'both'}:
            raise ValueError('vision JEV field mode must be auto, text, images or both')
        if self.refresh_strategy not in {'auto', 'change'}:
            raise ValueError('vision refresh strategy must be auto or change')
        if self.detector not in {"change", "yolo"}:
            raise ValueError("vision detector must be change or yolo")
        for name in ("sample_seconds", "local_refresh_seconds", "archive_seconds", "cooldown_seconds", "refresh_seconds",
                     "rolling_bytes", "memory_bytes", "retention_seconds", "overview_side", "main_image_bytes", "recall_photo_limit", "recent_scene_seconds", "main_scene_seconds", "field_image_limit", "field_pending_limit", "field_text_chars", "max_image_bytes", "timeout_seconds", "max_calls_per_hour", "portrait_limit", "face_min_size", "face_identity_limit"):
            if getattr(self, name) <= 0:
                raise ValueError(f"vision {name} must be positive")
        if not 0 < self.face_match_threshold < 1 or not 0 <= self.face_match_gap < 1 or not 0 < self.portrait_similarity_limit <= 1:
            raise ValueError('invalid face matching thresholds')

    @property
    def five_frame(self):
        return self.processing_mode == 'five_frame'

    @classmethod
    def from_env(cls):
        defaults = cls()
        local_model, local_endpoint = mlx_deployment()
        values = {}
        for name in cls.__dataclass_fields__:
            raw = os.getenv("JSHI_VISION_" + name.upper())
            if raw is not None:
                base = getattr(defaults, name)
                values[name] = raw.lower() in {"1", "true", "yes", "on"} if isinstance(base, bool) else type(base)(raw)
        if not values.get("api_key"):
            values["api_key"] = os.getenv("JSHI_API_DEEPSEEK_API_KEY", "")
        # Preserve explicitly configured cloud deployments and their legacy defaults.
        # A dedicated 4B is scoped to this launch, independent of the text deployment.
        slow = os.getenv('JSHI_MLX_SLOW_ENDPOINT')
        if slow:
            values.update(model=BRIEF_MLX_MODEL, endpoint=_local_v1(
                slow.rstrip('/'), '独立慢看须使用本机 /v1 地址'))
        if 'endpoint' not in values:
            values['endpoint'] = (local_endpoint if values.get('model', local_model) in {MLX_MODEL, local_model} else
                                  os.getenv('JSHI_API_DEEPSEEK_ENDPOINT') or 'https://api.deepseek.com/chat/completions')
        if 'model' not in values:
            values['model'] = local_model if cls(model=local_model, endpoint=values['endpoint']).local_mlx else 'deepseek-flash'
        if 'brief_model' not in values and 'brief_endpoint' not in values:
            brief_model, brief_endpoint = brief_deployment()
            values['brief_model'] = brief_model
            values['brief_endpoint'] = brief_endpoint
        return cls(**values)

    @property
    def field_capacity(self):
        from .contact_sheet import SHEET_SIZE
        return min(self.field_image_limit, 2 * SHEET_SIZE)

    @property
    def local_mlx(self):
        from .model import local_vision_endpoint
        # A loopback URL may also proxy a cloud model that needs its API key.
        return (self.model in {MLX_MODEL, BRIEF_MLX_MODEL, os.getenv('JSHI_MLX_MODEL') or MLX_MODEL}
                and bool(local_vision_endpoint(self.model, self.endpoint)))
