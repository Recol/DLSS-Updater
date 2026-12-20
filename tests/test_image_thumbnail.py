"""Thumbnail generation: JPEG draft decoding must not change output size."""
import io

import pytest
from PIL import Image

from dlss_updater import image_optimizer


def _jpeg(size) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, (200, 30, 30)).save(buf, format="JPEG", quality=90)
    return buf.getvalue()


def _png(size) -> bytes:
    buf = io.BytesIO()
    Image.new("RGBA", size, (0, 0, 255, 128)).save(buf, format="PNG")
    return buf.getvalue()


def _out_size(data: bytes):
    with Image.open(io.BytesIO(data)) as im:
        assert im.format == "WEBP"
        return im.size


@pytest.mark.parametrize("size, expected", [
    # library_hero: drafted to 1/2, then resized. 419 not 420: int(1240 *
    # (420 / 1240)) truncates 419.999..., exactly as before draft was added.
    ((3840, 1240), (1300, 419)),
    ((460, 215), (460, 215)),      # header.jpg: never upscaled
    ((1000, 1500), (420, 630)),    # portrait: scaled by width
])
def test_jpeg_output_size_is_unchanged_by_draft(size, expected):
    assert _out_size(image_optimizer._process_thumbnail_sync(_jpeg(size))) == expected


def test_draft_is_used_for_large_jpegs(monkeypatch):
    from PIL import JpegImagePlugin

    seen = []
    real_draft = JpegImagePlugin.JpegImageFile.draft

    def spy(self, mode, size):
        r = real_draft(self, mode, size)
        seen.append(self.size)
        return r

    monkeypatch.setattr(JpegImagePlugin.JpegImageFile, "draft", spy)
    image_optimizer._process_thumbnail_sync(_jpeg((3840, 1240)))
    assert seen == [(1920, 620)]


def test_png_with_alpha_still_works():
    assert _out_size(image_optimizer._process_thumbnail_sync(_png((2000, 1000)))) == (840, 420)


@pytest.mark.anyio
async def test_save_thumbnail_writes_file(tmp_path):
    out = tmp_path / "t.webp"
    await image_optimizer.save_thumbnail(_jpeg((3840, 1240)), out)
    assert _out_size(out.read_bytes()) == (1300, 419)
