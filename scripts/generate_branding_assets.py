"""从用户原始 JPG 确定性生成品牌 PNG、SVG 包装和多尺寸 ICO。"""

from __future__ import annotations

import argparse
import base64
import hashlib
import struct
import sys
from pathlib import Path
from typing import Any, cast

from PySide6.QtCore import QBuffer, QIODevice, QRect, QSize, Qt
from PySide6.QtGui import QGuiApplication, QImage, QImageReader, QPainter

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SOURCE = PROJECT_ROOT / "assets" / "branding" / "otto_karius_1957.jpg"
DEFAULT_OUTPUT = PROJECT_ROOT / "assets" / "icons"
EXPECTED_SOURCE_SIZE = (1454, 1437)
EXPECTED_SOURCE_BYTES = 1_435_098
EXPECTED_SOURCE_SHA256 = "99900cec64266cd7c47906fe04c7212c03036642add8c177fa95d708f21b10eb"
PNG_SIZE = 512
ICO_SIZES = (16, 24, 32, 48, 64, 128, 256)
MARGIN_RATIO = 0.04


class BrandingGenerationError(RuntimeError):
    """原图或输出不符合品牌资源约束。"""


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _load_source(source: Path) -> QImage:
    if not source.is_file():
        raise BrandingGenerationError(f"品牌源图不存在：{source}")
    if source.stat().st_size != EXPECTED_SOURCE_BYTES:
        raise BrandingGenerationError(f"品牌源图字节数异常：{source.stat().st_size}，原图不得改写")
    digest = _sha256(source)
    if digest != EXPECTED_SOURCE_SHA256:
        raise BrandingGenerationError(f"品牌源图 SHA-256 不匹配：{digest}")
    reader = QImageReader(str(source))
    reader.setAutoTransform(True)
    reader.setDecideFormatFromContent(True)
    image = reader.read()
    if image.isNull():
        raise BrandingGenerationError(f"无法读取品牌源图：{reader.errorString()}")
    if (image.width(), image.height()) != EXPECTED_SOURCE_SIZE:
        raise BrandingGenerationError(f"品牌源图尺寸异常：{image.width()}x{image.height()}")
    return image


def _square_with_transparent_padding(source: QImage, size: int) -> QImage:
    """等比缩放完整源图并居中到透明方形画布，不做裁切或重绘。"""
    if size <= 0:
        raise ValueError("品牌图像尺寸必须大于 0。")
    margin = max(1, round(size * MARGIN_RATIO))
    available = max(1, size - margin * 2)
    scaled_size = source.size().scaled(
        QSize(available, available),
        Qt.AspectRatioMode.KeepAspectRatio,
    )
    scaled = source.scaled(
        scaled_size,
        Qt.AspectRatioMode.KeepAspectRatio,
        Qt.TransformationMode.SmoothTransformation,
    )
    canvas = QImage(
        size,
        size,
        QImage.Format.Format_ARGB32_Premultiplied,
    )
    canvas.fill(Qt.GlobalColor.transparent)
    left = (size - scaled.width()) // 2
    top = (size - scaled.height()) // 2
    painter = QPainter(canvas)
    try:
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        painter.drawImage(QRect(left, top, scaled.width(), scaled.height()), scaled)
    finally:
        painter.end()
    return canvas


def _png_bytes(image: QImage) -> bytes:
    payload = QBuffer()
    if not payload.open(QIODevice.OpenModeFlag.WriteOnly):
        raise BrandingGenerationError("无法创建 PNG 内存缓冲。")
    if not image.save(payload, cast(Any, "PNG")):
        raise BrandingGenerationError("Qt 无法编码 PNG。")
    return bytes(payload.data().data())


def _svg_wrapper(png_bytes: bytes) -> bytes:
    encoded = base64.b64encode(png_bytes).decode("ascii")
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" '
        'width="512" height="512" viewBox="0 0 512 512" '
        'role="img" aria-label="GOH Mod Workbench by Otto Karius">\n'
        "  <title>GOH Mod Workbench by Otto Karius</title>\n"
        '  <image width="512" height="512" '
        f'href="data:image/png;base64,{encoded}"/>\n'
        "</svg>\n"
    )
    return svg.encode("utf-8")


def _ico_bytes(frames: tuple[tuple[int, bytes], ...]) -> bytes:
    if not frames:
        raise BrandingGenerationError("ICO 至少需要一个尺寸。")
    header = struct.pack("<HHH", 0, 1, len(frames))
    entries: list[bytes] = []
    payloads: list[bytes] = []
    offset = 6 + 16 * len(frames)
    for size, payload in frames:
        if size not in ICO_SIZES:
            raise BrandingGenerationError(f"不支持的 ICO 尺寸：{size}")
        encoded_size = 0 if size == 256 else size
        entries.append(
            struct.pack(
                "<BBBBHHII",
                encoded_size,
                encoded_size,
                0,
                0,
                1,
                32,
                len(payload),
                offset,
            )
        )
        payloads.append(payload)
        offset += len(payload)
    return header + b"".join(entries) + b"".join(payloads)


def generate(source: Path, output_dir: Path) -> dict[str, str]:
    """生成全部确定性资源，并在前后验证原始 JPG 字节未变化。"""
    original_hash = _sha256(source)
    image = _load_source(source)
    output_dir.mkdir(parents=True, exist_ok=True)
    png_image = _square_with_transparent_padding(image, PNG_SIZE)
    png_payload = _png_bytes(png_image)
    (output_dir / "app.png").write_bytes(png_payload)
    (output_dir / "app.svg").write_bytes(_svg_wrapper(png_payload))
    ico_frames = tuple(
        (
            size,
            _png_bytes(_square_with_transparent_padding(image, size)),
        )
        for size in ICO_SIZES
    )
    (output_dir / "app.ico").write_bytes(_ico_bytes(ico_frames))
    if _sha256(source) != original_hash:
        raise BrandingGenerationError("生成过程中原始 JPG 被改写，已停止。")
    return {
        "source_sha256": original_hash,
        "app.png": _sha256(output_dir / "app.png"),
        "app.svg": _sha256(output_dir / "app.svg"),
        "app.ico": _sha256(output_dir / "app.ico"),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=DEFAULT_SOURCE)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT)
    arguments = parser.parse_args(sys.argv[1:] if argv is None else argv)
    application = QGuiApplication.instance()
    owned_application = application is None
    if owned_application:
        application = QGuiApplication([sys.argv[0]])
    try:
        hashes = generate(arguments.source, arguments.output_dir)
    except BrandingGenerationError as exc:
        print(f"品牌资源生成失败：{exc}", file=sys.stderr)
        return 1
    finally:
        if owned_application:
            application.quit()
    for name, digest in hashes.items():
        print(f"{name}: {digest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
