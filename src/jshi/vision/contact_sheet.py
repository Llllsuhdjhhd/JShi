"""Numbered, chronological camera views for one model image attachment."""
from datetime import datetime
from io import BytesIO
from math import isfinite

SHEET_SIZE = 6
TILE_SIDE = 320


def sample_time(captured):
    """Host-aligned sample clock with the UTC offset at capture (also across DST)."""
    if type(captured) not in (int, float) or not isfinite(captured) or captured <= 0:
        return '未知'
    try:
        clock = datetime.fromtimestamp(captured).astimezone().strftime('%Y-%m-%d %H:%M:%S %z')
    except (ValueError, OverflowError, OSError):
        return '未知'
    return clock[:-2] + ':' + clock[-2:]


def source_name(source):
    """Describe the camera without sending the phone's private device identifier."""
    if isinstance(source, str) and source.startswith('phone-'):
        return {'user':'手机前置镜头', 'environment':'手机后置镜头'}.get(source.rsplit('-', 1)[-1], '手机镜头')
    return {'browser':'浏览器摄像头', 'photo':'手动选入照片（时间为输入采样时间）',
            'camera':'摄像头', 'visual':'视觉输入', 'phone':'手机镜头'}.get(source, '来源未标明')


def frame_person(person, *, brief=False):
    ref = person.get('face_ref')
    label = person.get('label')
    fields = {}
    if ref:
        fields['面孔代号' if brief else 'face_ref'] = ref
    if label and (person.get('object_id') or label != ref):
        fields['称呼' if brief else 'label'] = label
    if person.get('basis'):
        fields['依据' if brief else 'basis'] = person['basis']
    return fields


def frame_context(row, *, description_limit=80):
    """Only facts bound to this sample; no inherited narrative or storage references."""
    description = (row.get('description') or '').strip()
    info = {'采样时间':sample_time(row.get('captured')), '来源':source_name(row.get('source')),
            '本帧背景':(description[:description_limit-1] + '…' if len(description) > description_limit else description)
            or ('已有独立描述，本次未提供摘录' if 'retention_rank' in row else '尚无本帧独立描述')}
    if row.get('unresolved_scene'):
        info['与原场的关系'] = '待核对'
    if row.get('local_cues'):
        info['本地检测线索'] = row['local_cues']
    if row.get('place'):
        info['地点'] = {k:v for k,v in row['place'].items() if k in ('name', 'status')}
    if row.get('people'):
        info['人物'] = [frame_person(person) for person in row['people']]
    return info


def contact_sheet(tiles, *, side=TILE_SIDE, captions=None, overview=False):
    """Number a chronological page. A fast overview can hold the full field on one sheet."""
    from PIL import Image, ImageDraw

    capacity = SHEET_SIZE * 2 if overview else SHEET_SIZE
    if (not 1 <= len(tiles) <= capacity or side < 1 or (overview and captions is None)
            or (captions is not None and len(captions) != len(tiles))):
        raise ValueError(f'每页拼图需要 1 至 {capacity} 张图片和有效的尺寸')
    views = []
    for source, age in tiles:
        with Image.open(BytesIO(source)) as picture:
            if overview:
                picture.draft('RGB', (side*2, side*2))
            picture.thumbnail((side, side), Image.Resampling.LANCZOS)
            views.append((picture.convert('RGB'), age))

    gutter, header = 4, 20
    if overview:
        # Keep distinct sample clocks legible even when all tiles are hours old.
        header = 32
        labels = [f'{i} {clock[:10]} -{age:.0f}s\n{clock[11:]}'
                  for i, ((_, age), clock) in enumerate(zip(views, captions), 1)]
    else:
        labels = [f'{i}  {captions[i-1]}  -{age:g}s' if captions else f'{i}  -{age:g}s'
                  for i, (_, age) in enumerate(views, 1)]
    # Even at the smallest byte budget, labels must not spill into adjacent cells.
    from PIL import ImageFont
    font = ImageFont.load_default()
    label_width = max(int(font.getlength(line)) for text in labels for line in text.splitlines()) + 6
    width = max(label_width, max(view.width for view, _ in views))
    height = max(view.height for view, age in views)
    columns = min(4 if overview and len(views) > 9 else 3, len(views))
    rows = (len(views) + columns - 1) // columns
    canvas = Image.new('RGB', (columns*(width+gutter), rows*(height+header+gutter)), 'white')
    draw = ImageDraw.Draw(canvas)
    for index, (view, age) in enumerate(views):
        left = (index % columns) * (width+gutter)
        top = (index // columns) * (height+header+gutter)
        draw.text((left+2, top+2), labels[index], fill='black', font=font)
        canvas.paste(view, (left+(width-view.width)//2, top+header+(height-view.height)//2))
    with BytesIO() as output:
        canvas.save(output, 'JPEG', quality=82)
        return output.getvalue()
