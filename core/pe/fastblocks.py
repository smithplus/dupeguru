# This software is licensed under the "GPLv3" License as described in the "LICENSE" file,
# which should be included with this package. The terms are also available at
# http://www.gnu.org/licenses/gpl-3.0.html

"""Fast, process-safe picture block extraction.

This module is used by :func:`core.pe.matchblock.prepare_pictures` to compute picture blocks in
worker processes. It does not depend on Qt, so it can run in any process.

Speed-ups compared to the Qt code path:

* JPEG files are decoded in "draft" mode: libjpeg scales the picture down by up to 8 while
  decoding, which skips most of the inverse DCT work. Blocks are averages of 1/225th of the
  picture, so the result is almost identical to a full decode.
* RAW files (NEF, CR2, CR3, ARW, DNG, ...) are not developed: the JPEG preview embedded by the
  camera is used instead (through ``rawpy``/LibRaw, when installed).
* Block averages are computed with a box resampling and numpy instead of one call per block.

Every public function returns plain Python data so that results can be pickled back to the main
process.
"""

import io
import logging
import os

import warnings

# Pillow warns about odd but readable files (palette transparency, truncated EXIF): not useful here.
warnings.filterwarnings("ignore", category=UserWarning, module=r"PIL\..*")

try:
    import numpy as np
    from PIL import Image, ImageFile

    ImageFile.LOAD_TRUNCATED_IMAGES = True
    Image.MAX_IMAGE_PIXELS = None  # big panoramas and scans are legit pictures here
    AVAILABLE = True
except ImportError:  # pragma: no cover
    AVAILABLE = False

try:
    import rawpy

    RAW_AVAILABLE = True
except ImportError:  # pragma: no cover
    RAW_AVAILABLE = False

RAW_EXTS = {"nef", "nrw", "cr2", "cr3", "crw", "arw", "srf", "sr2", "dng", "raf", "orf", "rw2", "pef", "srw", "x3f"}
# Formats Pillow decodes on its own (on top of those dupeGuru already handles through Qt).
PILLOW_EXTS = {"psd"}

# Smallest side we ask libjpeg to keep when decoding in draft mode. 15 blocks per side means at
# least 16 pixels per block, which is plenty for an average color.
DRAFT_MIN_SIDE = 240

# LibRaw "flip" value -> EXIF orientation
_RAW_FLIP_TO_ORIENTATION = {0: 1, 3: 3, 5: 8, 6: 6}


def get_ext(path):
    return os.path.splitext(path)[1][1:].lower()


def extra_handled_exts():
    """Extensions this module adds on top of the ones dupeGuru handles through Qt."""
    if not AVAILABLE:
        return set()
    result = set(PILLOW_EXTS)
    if RAW_AVAILABLE:
        result |= RAW_EXTS
    return result


# Pixels per block side after resampling. The picture is resampled (box filter, i.e. exact
# averages) to a square of BLOCK_RESOLUTION * block_count_per_side pixels before computing blocks.
BLOCK_RESOLUTION = 8

_ORIENTATION_TRANSPOSE = {}


def _transpose_for(orientation):
    if not _ORIENTATION_TRANSPOSE:
        T = Image.Transpose
        _ORIENTATION_TRANSPOSE.update(
            {
                2: [T.FLIP_LEFT_RIGHT],
                3: [T.ROTATE_180],
                4: [T.FLIP_TOP_BOTTOM],
                5: [T.TRANSPOSE],
                6: [T.ROTATE_270],
                7: [T.TRANSVERSE],
                8: [T.ROTATE_90],
            }
        )
    return _ORIENTATION_TRANSPOSE.get(orientation, [])


def orient(image, orientation):
    """Apply EXIF ``orientation`` (1-8) to a PIL image, like ``ImageOps.exif_transpose``."""
    for method in _transpose_for(int(orientation or 1)):
        image = image.transpose(method)
    return image


def blocks_from_image(image, block_count_per_side, orientation=1):
    """Mean color of each of the ``block_count_per_side`` ** 2 blocks of an RGB PIL image.

    Unlike the Qt implementation, which uses whole-pixel block sizes and ignores the leftover
    pixels on the right and bottom edges, blocks here cover exact proportional areas of the
    picture. That makes blocks of the same picture at different sizes (full decode, reduced JPEG
    decode, a smaller export) much closer to each other: in our measurements, the worst match % of
    a picture against its own reduced decode went from 93 to 99.
    """
    if not (image.width and image.height):
        return []
    n = block_count_per_side
    k = BLOCK_RESOLUTION
    small = image.resize((n * k, n * k), Image.BOX)
    small = orient(small, orientation)
    arr = np.asarray(small, dtype=np.uint32)
    means = arr.reshape(n, k, n, k, 3).sum(axis=(1, 3)) // (k * k)
    return [tuple(int(c) for c in px) for px in means.reshape(-1, 3)]


def _exif_orientation(image):
    try:
        value = image.getexif().get(0x0112)
        return int(value) if value else 1
    except Exception:
        return 1


def _psd_thumbnail(path):
    """Fallback for PSD files Pillow can't decode (16 bits, ...): embedded JPEG thumbnail."""
    import struct

    with open(path, "rb") as fp:
        header = fp.read(26)
        if header[:4] != b"8BPS":
            return None
        (color_mode_len,) = struct.unpack(">I", fp.read(4))
        fp.seek(color_mode_len, 1)
        (resources_len,) = struct.unpack(">I", fp.read(4))
        end = fp.tell() + resources_len
        while fp.tell() < end:
            if fp.read(4) != b"8BIM":
                return None
            (res_id,) = struct.unpack(">H", fp.read(2))
            (name_len,) = struct.unpack(">B", fp.read(1))
            fp.seek(name_len + ((name_len + 1) % 2), 1)
            (size,) = struct.unpack(">I", fp.read(4))
            data = fp.read(size + (size % 2))
            if res_id in (1036, 1033):
                # 28 bytes of thumbnail header, then JFIF data
                return Image.open(io.BytesIO(data[28:size]))
    return None


def _open_raw(path):
    """Returns (PIL image, orientation, (width, height)) using the embedded preview."""
    with rawpy.imread(path) as raw:
        sizes = raw.sizes
        orientation = _RAW_FLIP_TO_ORIENTATION.get(sizes.flip, 1)
        dimensions = (sizes.width, sizes.height)
        thumb = raw.extract_thumb()
    if thumb.format == rawpy.ThumbFormat.JPEG:
        image = Image.open(io.BytesIO(thumb.data))
        # Some cameras (Canon) also set the orientation in the preview's EXIF. The RAW one wins.
    else:
        image = Image.fromarray(thumb.data)
    return image, orientation, dimensions


def read_header(path):
    """Cheap ``(orientation, (width, height))`` without decoding pixels."""
    if get_ext(path) in RAW_EXTS:
        if not RAW_AVAILABLE:
            raise OSError("rawpy isn't installed, can't read RAW file %s" % path)
        with rawpy.imread(path) as raw:
            sizes = raw.sizes
            return _RAW_FLIP_TO_ORIENTATION.get(sizes.flip, 1), (sizes.width, sizes.height)
    with Image.open(path) as image:
        return _exif_orientation(image), image.size


def open_picture(path, draft=True):
    """Open ``path`` and return ``(rgb_pil_image, orientation, (width, height))``.

    ``width``/``height`` are the dimensions of the stored picture (before orientation), like
    ``QImageReader.size()``.
    """
    ext = get_ext(path)
    if ext in RAW_EXTS:
        if not RAW_AVAILABLE:
            raise OSError("rawpy isn't installed, can't read RAW file %s" % path)
        image, orientation, dimensions = _open_raw(path)
    else:
        try:
            image = Image.open(path)
        except Exception:
            image = _psd_thumbnail(path) if ext == "psd" else None
            if image is None:
                raise
        orientation = _exif_orientation(image)
        dimensions = image.size
    if draft and image.format == "JPEG":
        image.draft("RGB", (DRAFT_MIN_SIDE, DRAFT_MIN_SIDE))
    try:
        if getattr(image, "n_frames", 1) > 1:
            image.seek(0)
        if image.mode != "RGB":
            image = image.convert("RGB")
        else:
            image.load()
    except Exception:
        if ext != "psd":
            raise
        image = _psd_thumbnail(path)
        if image is None:
            raise
        image = image.convert("RGB")
    return image, orientation, dimensions


def analyze(path, block_count_per_side, match_rotated, draft=True):
    """Compute what ``prepare_pictures`` needs for ``path``.

    Returns a dict with ``blocks`` (a list of 8 block lists, one per orientation, as stored in the
    cache), ``orientation`` and ``dimensions``. Raises on unreadable files.
    """
    image, orientation, dimensions = open_picture(path, draft=draft)
    if match_rotated:
        blocks = [blocks_from_image(image, block_count_per_side, o) for o in range(1, 9)]
    else:
        blocks = [[]] * 8
        blocks[max(orientation - 1, 0)] = blocks_from_image(image, block_count_per_side, orientation)
    return {"blocks": blocks, "orientation": orientation, "dimensions": dimensions}


def worker(args):
    """Entry point for worker processes. Never raises: errors are returned as strings."""
    path, block_count_per_side, match_rotated, draft = args
    try:
        result = analyze(path, block_count_per_side, match_rotated, draft=draft)
        try:
            result["mtime"] = int(os.stat(path).st_mtime)
        except OSError:
            result["mtime"] = 0
        return path, result, None
    except MemoryError:
        return path, None, "MemoryError"
    except Exception as e:
        logging.debug("fastblocks couldn't read %s: %s", path, e)
        return path, None, "%s: %s" % (type(e).__name__, e)
