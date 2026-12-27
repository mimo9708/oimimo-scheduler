"""图片处理工具 — 生成三级图片（原图/缩略图/预览）

从旧版 app/utils/image_processor.py 移植（纯函数，无架构依赖）。
"""

import os
import io
import logging

from PIL import Image

logger = logging.getLogger(__name__)

# 图片处理配置
THUMB_SIZE = (200, 200)
THUMB_BG = (255, 255, 255)  # Spec 28 D2: contain letterbox 白色底
PREVIEW_WIDTH = 800
ALLOWED_EXTS = {'.png', '.jpg', '.jpeg', '.gif', '.webp', '.bmp'}
MAX_UPLOAD_SIZE = 10 * 1024 * 1024  # 10MB
# Spec 86：异常超大文件硬上限（拦截明显异常输入，防解码撑爆内存；正常略超 10MB 的文件不触此上限）
HARD_UPLOAD_SIZE = 50 * 1024 * 1024  # 50MB
# Spec 86：压缩质量档位（JPEG/WebP 用 quality；从高到低逐档降）
_JPEG_QUALITIES = (95, 90, 85, 80, 75, 70, 65, 60)
# Spec 86：像素兜底缩放下限（最长边，像素；降到该值仍超限则拒绝）
_MIN_MAX_EDGE = 2000
# Spec 86：像素兜底缩放步进系数（每档乘 0.9，逐步缩小）
_SCALE_STEP = 0.9


def decode_image_bytes(img_data: bytes):
    """把字节流解码为 PIL Image，内容非法时一律抛 ValueError（A-59-2）。

    全项目唯一的图片解码入口——"改一处全项目生效"。

    背景（缺陷 A-59-2 根因）：Pillow 对无法识别的内容抛
    ``UnidentifiedImageError``，它继承 ``OSError`` 而非 ``ValueError``，
    落到路由的 ``except Exception`` 会被返回 500。用户上传 0 字节文件或
    改了扩展名的文本属于**输入错误**，应得 400 + 可读提示，而不是服务器错误。

    另外 ``Image.open`` 是懒加载（只读文件头），损坏数据在后续 ``convert``
    / ``resize`` 才暴露——因此这里显式 ``load()`` 强制完整解码，
    让所有内容类错误都在本函数内归口。

    Args:
        img_data: 图片原始字节

    Returns:
        PIL.Image.Image 实例（已强制解码）

    Raises:
        ValueError: 内容无法识别 / 损坏截断 / 像素超限 / 格式非法
    """
    from PIL import Image, UnidentifiedImageError

    try:
        img = Image.open(io.BytesIO(img_data))
        img.load()  # 强制完整解码，避免损坏数据逃逸到后续处理才炸
        return img
    except UnidentifiedImageError:
        raise ValueError('无法识别的图片内容，请确认选择的是完整有效的图片文件') from None
    except Image.DecompressionBombError:
        raise ValueError('图片像素尺寸过大，请换一张常规尺寸的图片') from None
    except OSError as exc:  # 截断图片：image file is truncated
        raise ValueError(f'图片内容损坏或不完整（{exc}）') from exc


def _save_bytes(img, fmt, quality=None) -> bytes:
    """把 PIL 图片按格式/质量落盘到内存，返回字节。png 走 optimize。"""
    buf = io.BytesIO()
    if fmt in ('JPEG', 'WEBP'):
        img.save(buf, fmt, quality=quality)
    else:
        # PNG：optimize 优化体积；透明需保留 RGBA
        if fmt == 'PNG':
            img.save(buf, 'PNG', optimize=True)
        else:
            img.save(buf, fmt)
    return buf.getvalue()


def compress_to_limit(img, ext: str, max_bytes: int = MAX_UPLOAD_SIZE) -> tuple:
    """Spec 86：把超限图片压缩到 max_bytes 以内，画质优先，只降到刚好达标。

    策略（D1=A 质量优先 / D2 只刚好达标 / D5 保持原格式）：
      1) 先按原格式从高质量逐档下调 quality（PNG 走 optimize），首次 <= 上限即停；
      2) 降质量到下限（60）仍超限，才按 0.9 步进等比缩小像素，每缩一档重走质量档，
         缩到「刚好 <= 上限」那一档即停；
      3) 最长边缩到 _MIN_MAX_EDGE 且 quality 60 仍超限 → 抛 ValueError（防死循环）。

    Args:
        img: 已解码的 PIL.Image（内容非法已由 decode_image_bytes 拦截）
        ext: 原始扩展名（含点，如 '.png'）
        max_bytes: 目标字节上限

    Returns:
        (bytes, 最终保存格式后缀如 '.jpg' / '.png')
    """
    from PIL import Image

    ext = ext.lower()
    is_png = ext == '.png'

    # 透明图（PNG 带 alpha）：压缩时必须保留 RGBA，否则白底误判为「压不动」
    has_alpha = img.mode in ('RGBA', 'LA') or (img.mode == 'P' and 'transparency' in img.info)

    def _try(work_img, quality):
        if is_png:
            # PNG 无 quality：用 optimize 压缩；透明图保留 RGBA，非透明转 RGB
            work = work_img.convert('RGBA') if has_alpha else work_img.convert('RGB')
            png_bytes = _save_bytes(work, 'PNG')
            if len(png_bytes) <= max_bytes:
                return png_bytes, '.png'
            # PNG optimize 仍超限 → 兜底转 JPEG（D5；透明底铺白）
            if has_alpha:
                bg = work.convert('RGBA')
                flat = Image.new('RGB', bg.size, (255, 255, 255))
                flat.paste(bg, mask=bg.split()[3])
                work = flat
            return _save_bytes(work.convert('RGB'), 'JPEG', quality=quality), '.jpg'
        # JPEG / WebP / 其他：按质量重编码
        fmt = 'WEBP' if ext == '.webp' else 'JPEG'
        work = work_img.convert('RGB') if work_img.mode in ('RGBA', 'LA', 'P') else work_img
        if work.mode in ('RGBA', 'LA') and fmt == 'JPEG':
            work = work.convert('RGB')
        return _save_bytes(work, fmt, quality=quality), ('.webp' if fmt == 'WEBP' else '.jpg')

    # 阶段 1：质量降档（不缩尺寸）
    for q in _JPEG_QUALITIES:
        data, out_fmt = _try(img, q)
        if len(data) <= max_bytes:
            return data, out_fmt

    # 阶段 2：像素兜底（等比缩小，每档重走质量档）
    w, h = img.size
    max_edge = max(w, h)
    scale = _SCALE_STEP
    while max_edge * scale >= _MIN_MAX_EDGE:
        nw = max(1, int(w * scale))
        nh = max(1, int(h * scale))
        shrunk = img.resize((nw, nh), Image.LANCZOS)
        for q in _JPEG_QUALITIES:
            data, out_fmt = _try(shrunk, q)
            if len(data) <= max_bytes:
                return data, out_fmt
        w, h = nw, nh
        scale *= _SCALE_STEP

    # 阶段 3：极限仍超限 → 拒绝（防死循环）
    raise ValueError('图片过大，压缩后仍超过 10MB，请更换或缩小后再上传')


def _resolve_original_bytes(img_data, img, ext) -> tuple:
    """Spec 86：决定「原图」最终落盘字节。

    ≤10MB 原样返回（零重编码，D4）；>10MB 调 compress_to_limit 压缩（D3 存压缩后版本）。
    返回 (bytes, 最终扩展名, 是否压缩)。
    """
    if len(img_data) <= MAX_UPLOAD_SIZE:
        return img_data, ext, False
    data, out_ext = compress_to_limit(img, ext, MAX_UPLOAD_SIZE)
    return data, out_ext, True


def _make_contain_thumb(img_rgb, size=THUMB_SIZE, bg_color=THUMB_BG):
    """contain + letterbox 缩略图：完整保留图片内容，居中放置在指定背景色上。

    替代原 center crop 模式（Spec 28 D2/D3）。
    """
    from PIL import Image
    w, h = img_rgb.size
    ratio = min(size[0] / w, size[1] / h)
    new_w, new_h = int(w * ratio), int(h * ratio)
    thumb = img_rgb.resize((new_w, new_h), Image.LANCZOS)
    canvas = Image.new('RGB', size, bg_color)
    offset_x = (size[0] - new_w) // 2
    offset_y = (size[1] - new_h) // 2
    canvas.paste(thumb, (offset_x, offset_y))
    return canvas


def process_image_file(file_path: str, order_id: int, upload_orders_dir: str) -> dict:
    """处理本地图片文件，生成三级图片（原图 + 缩略图 + 预览图）

    Args:
        file_path: 源图片绝对路径
        order_id: 订单ID
        upload_orders_dir: uploads/orders/ 目录路径

    Returns:
        {'image_url': str, 'image_path': str, 'thumb_url': str, 'original_url': str}
    """
    ext = os.path.splitext(file_path)[1].lower()
    if ext not in ALLOWED_EXTS:
        raise ValueError(f"不支持的图片格式: {ext}")

    # 创建订单专属目录
    order_dir = os.path.join(upload_orders_dir, str(order_id))
    os.makedirs(order_dir, exist_ok=True)

    # 解码图片（统一入口：内容非法 → ValueError，由路由归 400，见 A-59-2）
    with open(file_path, 'rb') as src_f:
        raw_bytes = src_f.read()
        img = decode_image_bytes(raw_bytes)

    # RGBA/调色板 → RGB
    if img.mode in ('RGBA', 'P'):
        img_rgb = img.convert('RGBA')
    else:
        img_rgb = img.convert('RGB')

    # Spec 86：>10MB 自动压缩（D4 ≤10MB 零重编码；D3 存压缩后版本）
    compressed = False
    final_ext = ext
    if len(raw_bytes) > MAX_UPLOAD_SIZE:
        raw_bytes, final_ext, compressed = _resolve_original_bytes(raw_bytes, img, ext)

    # 保存原图（压缩后可能改扩展名）
    original_name = f'original{final_ext}'
    original_path = os.path.join(order_dir, original_name)
    with open(original_path, 'wb') as f:
        f.write(raw_bytes)

    # 生成缩略图 (200x200, contain + letterbox, WebP) — Spec 28 D2/D3
    thumb_img = _make_contain_thumb(img_rgb)
    thumb_path = os.path.join(order_dir, 'thumbnail.webp')
    thumb_img.save(thumb_path, 'WEBP', quality=85)

    # 生成预览图 (800px宽, 等比缩放, WebP)
    preview_img = img_rgb.copy()
    pw, ph = preview_img.size
    if pw > PREVIEW_WIDTH:
        ratio = PREVIEW_WIDTH / pw
        new_h = int(ph * ratio)
        preview_img = preview_img.resize((PREVIEW_WIDTH, new_h), Image.LANCZOS)
    preview_path = os.path.join(order_dir, 'preview.webp')
    preview_img.save(preview_path, 'WEBP', quality=72)  # Spec 30 D5: 88→72, 体积降30-40%, 视觉差异极小

    # 构建 URL 路径
    image_url = f'/uploads/orders/{order_id}/preview.webp'
    thumb_url = f'/uploads/orders/{order_id}/thumbnail.webp'
    image_path = f'orders/{order_id}/original{final_ext}'
    original_url = f'/uploads/{image_path}'

    logger.info("订单 #%d 图片处理完成: %s", order_id, image_path)

    return {
        'image_url': image_url,
        'image_path': image_path,
        'thumb_url': thumb_url,
        'original_url': original_url,
        'original_size': len(raw_bytes),
        'compressed': compressed,
    }


def process_uploaded_file(file_storage, order_id: int, upload_orders_dir: str) -> dict:
    """处理 Flask FileStorage 上传的图片

    Args:
        file_storage: Flask request.files['image'] 对象
        order_id: 订单ID
        upload_orders_dir: uploads/orders/ 目录路径

    Returns:
        与 process_image_file 相同的 dict 结构
    """
    ext = os.path.splitext(file_storage.filename)[1].lower()
    if ext not in ALLOWED_EXTS:
        raise ValueError(f"不支持的图片格式: {ext}")

    # 创建订单专属目录
    order_dir = os.path.join(upload_orders_dir, str(order_id))
    os.makedirs(order_dir, exist_ok=True)

    # 读取图片数据
    img_data = file_storage.read()
    img = decode_image_bytes(img_data)

    # RGBA/调色板 → RGB
    if img.mode in ('RGBA', 'P'):
        img_rgb = img.convert('RGBA')
    else:
        img_rgb = img.convert('RGB')

    # Spec 86：>10MB 自动压缩（D4 ≤10MB 零重编码；D3 存压缩后版本）
    compressed = False
    final_ext = ext
    if len(img_data) > MAX_UPLOAD_SIZE:
        img_data, final_ext, compressed = _resolve_original_bytes(img_data, img, ext)

    # 保存原图（压缩后可能改扩展名）
    original_name = f'original{final_ext}'
    original_path = os.path.join(order_dir, original_name)
    with open(original_path, 'wb') as f:
        f.write(img_data)

    # 生成缩略图 (200x200, contain + letterbox, WebP) — Spec 28 D2/D3
    thumb_img = _make_contain_thumb(img_rgb)
    thumb_path = os.path.join(order_dir, 'thumbnail.webp')
    thumb_img.save(thumb_path, 'WEBP', quality=85)

    # 生成预览图 (800px宽, 等比缩放, WebP)
    preview_img = img_rgb.copy()
    pw, ph = preview_img.size
    if pw > PREVIEW_WIDTH:
        ratio = PREVIEW_WIDTH / pw
        new_h = int(ph * ratio)
        preview_img = preview_img.resize((PREVIEW_WIDTH, new_h), Image.LANCZOS)
    preview_path = os.path.join(order_dir, 'preview.webp')
    preview_img.save(preview_path, 'WEBP', quality=72)  # Spec 30 D5: 88→72, 体积降30-40%, 视觉差异极小

    # 构建 URL 路径
    image_url = f'/uploads/orders/{order_id}/preview.webp'
    thumb_url = f'/uploads/orders/{order_id}/thumbnail.webp'
    image_path = f'orders/{order_id}/original{final_ext}'
    original_url = f'/uploads/{image_path}'

    logger.info("订单 #%d 图片上传成功: %s", order_id, image_path)

    return {
        'image_url': image_url,
        'image_path': image_path,
        'thumb_url': thumb_url,
        'original_url': original_url,
        'original_size': len(img_data),
        'compressed': compressed,
    }


def process_uploaded_file_multi(file_storage, order_id: int, upload_orders_dir: str, img_key: str) -> dict:
    """处理 Flask FileStorage 上传的图片（P15d 多图版）

    与 process_uploaded_file 相同，但用 img_key 生成唯一文件名，
    使同一订单可保存多张图片而不互相覆盖。

    Args:
        file_storage: Flask request.files['image'] 对象
        order_id: 订单ID
        upload_orders_dir: uploads/orders/ 目录路径
        img_key: 单图唯一标识（如 uuid 短码），用于文件命名

    Returns:
        {'image_url': str, 'image_path': str, 'thumb_url': str, 'original_url': str}
    """
    ext = os.path.splitext(file_storage.filename)[1].lower()
    if ext not in ALLOWED_EXTS:
        raise ValueError(f"不支持的图片格式: {ext}")

    # 创建订单专属目录
    order_dir = os.path.join(upload_orders_dir, str(order_id))
    os.makedirs(order_dir, exist_ok=True)

    # 读取图片数据
    img_data = file_storage.read()
    img = decode_image_bytes(img_data)

    # RGBA/调色板 → RGB
    if img.mode in ('RGBA', 'P'):
        img_rgb = img.convert('RGBA')
    else:
        img_rgb = img.convert('RGB')

    # Spec 86：>10MB 自动压缩（D4 ≤10MB 零重编码；D3 存压缩后版本）
    compressed = False
    final_ext = ext
    if len(img_data) > MAX_UPLOAD_SIZE:
        img_data, final_ext, compressed = _resolve_original_bytes(img_data, img, ext)

    # 保存原图（文件名带 img_key 避免多图覆盖；压缩后可能改扩展名）
    original_name = f'original_{img_key}{final_ext}'
    original_path = os.path.join(order_dir, original_name)
    with open(original_path, 'wb') as f:
        f.write(img_data)

    # 生成缩略图 (200x200, contain + letterbox, WebP) — Spec 28 D2/D3
    thumb_img = _make_contain_thumb(img_rgb)
    thumb_name = f'thumb_{img_key}.webp'
    thumb_path = os.path.join(order_dir, thumb_name)
    thumb_img.save(thumb_path, 'WEBP', quality=85)

    # 生成预览图 (800px宽, 等比缩放, WebP)
    preview_img = img_rgb.copy()
    pw, ph = preview_img.size
    if pw > PREVIEW_WIDTH:
        ratio = PREVIEW_WIDTH / pw
        new_h = int(ph * ratio)
        preview_img = preview_img.resize((PREVIEW_WIDTH, new_h), Image.LANCZOS)
    preview_name = f'preview_{img_key}.webp'
    preview_path = os.path.join(order_dir, preview_name)
    preview_img.save(preview_path, 'WEBP', quality=72)  # Spec 30 D5: 88→72, 体积降30-40%, 视觉差异极小

    # 构建 URL 路径
    image_url = f'/uploads/orders/{order_id}/{preview_name}'
    thumb_url = f'/uploads/orders/{order_id}/{thumb_name}'
    image_path = f'orders/{order_id}/{original_name}'
    original_url = f'/uploads/{image_path}'

    logger.info("订单 #%d 多图上传成功: %s", order_id, image_path)

    return {
        'image_url': image_url,
        'image_path': image_path,
        'thumb_url': thumb_url,
        'original_url': original_url,
        'original_size': len(img_data),
        'compressed': compressed,
    }


def process_tool_image(file_storage, upload_scope_dir: str, scope_name: str,
                       owner_key, img_key: str) -> dict:
    """Spec 22 小工具通用图片处理（价目表例图等）

    与 process_uploaded_file_multi 同链路三级产物（原图/预览 800px/缩略 200×200），
    但 URL 前缀按 scope 参数化，不硬编码 /uploads/orders/。

    Args:
        file_storage: Flask request.files 对象
        upload_scope_dir: uploads/<scope_name>/ 目录绝对路径
        scope_name: 作用域名（如 'pricelist'），用于 URL 前缀
        owner_key: 归属实体标识（如价目表项目 id），作为子目录名
        img_key: 单图唯一标识（如 uuid 短码），用于文件命名

    Returns:
        {'image_url': str, 'image_path': str, 'thumb_url': str, 'original_url': str}
    """
    ext = os.path.splitext(file_storage.filename)[1].lower()
    if ext not in ALLOWED_EXTS:
        raise ValueError(f"不支持的图片格式: {ext}")

    # 创建作用域专属目录
    owner_dir = os.path.join(upload_scope_dir, str(owner_key))
    os.makedirs(owner_dir, exist_ok=True)

    # 读取图片数据
    img_data = file_storage.read()
    img = decode_image_bytes(img_data)

    # RGBA/调色板 → RGB
    if img.mode in ('RGBA', 'P'):
        img_rgb = img.convert('RGBA')
    else:
        img_rgb = img.convert('RGB')

    # Spec 86：>10MB 自动压缩（D4 ≤10MB 零重编码；D3 存压缩后版本）
    compressed = False
    final_ext = ext
    if len(img_data) > MAX_UPLOAD_SIZE:
        img_data, final_ext, compressed = _resolve_original_bytes(img_data, img, ext)

    # 保存原图（文件名带 img_key；压缩后可能改扩展名）
    original_name = f'original_{img_key}{final_ext}'
    original_path = os.path.join(owner_dir, original_name)
    with open(original_path, 'wb') as f:
        f.write(img_data)

    # 生成缩略图 (200x200, contain + letterbox, WebP) — Spec 28 D2/D3
    thumb_img = _make_contain_thumb(img_rgb)
    thumb_name = f'thumb_{img_key}.webp'
    thumb_img.save(os.path.join(owner_dir, thumb_name), 'WEBP', quality=85)

    # 生成预览图 (800px宽, 等比缩放, WebP)
    preview_img = img_rgb.copy()
    pw, ph = preview_img.size
    if pw > PREVIEW_WIDTH:
        ratio = PREVIEW_WIDTH / pw
        new_h = int(ph * ratio)
        preview_img = preview_img.resize((PREVIEW_WIDTH, new_h), Image.LANCZOS)
    preview_name = f'preview_{img_key}.webp'
    preview_img.save(os.path.join(owner_dir, preview_name), 'WEBP', quality=72)  # Spec 30 D5: 88→72, 体积降30-40%, 视觉差异极小

    # 构建 URL 路径（按 scope 前缀）
    image_url = f'/uploads/{scope_name}/{owner_key}/{preview_name}'
    thumb_url = f'/uploads/{scope_name}/{owner_key}/{thumb_name}'
    image_path = f'{scope_name}/{owner_key}/{preview_name}'
    original_url = f'/uploads/{scope_name}/{owner_key}/{original_name}'

    logger.info("小工具图片上传成功 [%s/%s]: %s", scope_name, owner_key, image_path)

    return {
        'image_url': image_url,
        'image_path': image_path,
        'thumb_url': thumb_url,
        'original_url': original_url,
        'original_size': len(img_data),
        'compressed': compressed,
    }


def save_without_pillow(file_storage, order_id: int, upload_orders_dir: str) -> dict:
    """Pillow 未安装时的回退方案：直接保存文件，不生成缩略图/预览图

    Args:
        file_storage: Flask FileStorage 对象
        order_id: 订单ID
        upload_orders_dir: uploads/orders/ 目录路径

    Returns:
        {'image_url': str, 'image_path': str}
    """
    import time

    ext = os.path.splitext(file_storage.filename)[1].lower()
    order_dir = os.path.join(upload_orders_dir, str(order_id))
    os.makedirs(order_dir, exist_ok=True)

    safe_name = f'order_{order_id}_{int(time.time())}{ext}'
    filepath = os.path.join(order_dir, safe_name)
    file_storage.save(filepath)

    image_url = f'/uploads/orders/{order_id}/{safe_name}'
    logger.warning("Pillow 未安装，使用直接保存模式")

    return {
        'image_url': image_url,
        'image_path': f'orders/{order_id}',
    }
