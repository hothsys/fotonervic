"""Build a scrubbed JPEG/PNG/HEIC copy from one immutable read-only snapshot."""

import io
import os
import secrets
import struct
import warnings
import zlib
from dataclasses import dataclass

from PIL import Image, ImageChops, ImageFile, ImageStat
from PIL.ExifTags import IFD

from backend.heic_export import UnsupportedHeic, scrub_heic
from backend.pilflag import flag_lock

MAX_EXPORT_BYTES = 64 * 1024 * 1024
_MAX_PIXELS = 30_000_000
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_PNG_METADATA = {b"eXIf", b"tEXt", b"zTXt", b"iTXt", b"tIME"}
_PNG_DISPLAY = {b"PLTE", b"tRNS", b"sRGB", b"gAMA", b"cHRM", b"pHYs", b"sBIT", b"bKGD"}
_PNG_ESSENTIAL = {b"IHDR", b"IDAT", b"IEND"}
_PNG_COLOR = {b"gAMA", b"cHRM", b"sBIT", b"bKGD", b"sRGB", b"pHYs"}
_JPEG_QUALITY = 95
_TRANSPOSE = {
    2: Image.Transpose.FLIP_LEFT_RIGHT,
    3: Image.Transpose.ROTATE_180,
    4: Image.Transpose.FLIP_TOP_BOTTOM,
    5: Image.Transpose.TRANSPOSE,
    6: Image.Transpose.ROTATE_270,
    7: Image.Transpose.TRANSVERSE,
    8: Image.Transpose.ROTATE_90,
}


class UnsafeExport(ValueError):
    """Source cannot produce a verified scrubbed copy."""


@dataclass(frozen=True)
class ScrubbedImage:
    data: bytes
    format: str
    image_data_reencoded: bool


def _decode(data):
    if not data or len(data) > MAX_EXPORT_BYTES:
        raise UnsafeExport("Image is empty or exceeds the export size limit.")
    with flag_lock:
        if ImageFile.LOAD_TRUNCATED_IMAGES:
            raise UnsafeExport("A strict image check is unavailable.")
        try:
            with Image.open(io.BytesIO(data)) as opened:
                if opened.format not in ("JPEG", "PNG"):
                    raise UnsafeExport("Export supports JPEG and PNG only.")
                if (
                    opened.width * opened.height > _MAX_PIXELS
                    or getattr(opened, "n_frames", 1) != 1
                ):
                    raise UnsafeExport("Image is too large or has multiple frames.")
                opened.verify()
            with (
                warnings.catch_warnings(record=True) as diagnostics,
                Image.open(io.BytesIO(data)) as verified,
            ):
                warnings.simplefilter("always")
                verified.load()
                exif = verified.getexif()
                orientation = exif.get(274, 1)
                color_space = exif.get_ifd(IFD.Exif).get(40961)
                if diagnostics:
                    raise UnsafeExport("Image metadata could not be verified.")
                if type(orientation) is not int or orientation not in range(1, 9):
                    raise UnsafeExport("Image orientation could not be verified.")
                if verified.format == "PNG" and any(
                    key.casefold() in {"xml:com.adobe.xmp", "orientation"} for key in verified.info
                ):
                    raise UnsafeExport("PNG has another possible source of orientation metadata.")
                if verified.info.get("icc_profile") or color_space not in (None, 1):
                    raise UnsafeExport("This color profile cannot be removed safely.")
                return verified.copy(), verified.format, orientation
        except (
            OSError,
            SyntaxError,
            OverflowError,
            struct.error,
            Image.DecompressionBombError,
        ) as exc:
            raise UnsafeExport("Image did not pass a strict decode.") from exc


def _strip_png(data):
    """Preserve the image and known display chunks, never embedded text or EXIF."""
    if not data.startswith(_PNG_MAGIC):
        raise UnsafeExport("Invalid PNG header.")
    pieces = [_PNG_MAGIC]
    kept = set()
    exif_seen = False
    pos = len(_PNG_MAGIC)
    while pos + 12 <= len(data):
        size, kind = struct.unpack_from(">I4s", data, pos)
        end = pos + 12 + size
        if end > len(data):
            break
        if zlib.crc32(data[pos + 4 : end - 4]) != struct.unpack_from(">I", data, end - 4)[0]:
            raise UnsafeExport("PNG chunk integrity could not be verified.")
        if kind in _PNG_ESSENTIAL | _PNG_DISPLAY:
            pieces.append(data[pos:end])
            kept.add(kind)
        elif kind == b"eXIf":
            if exif_seen:
                raise UnsafeExport("PNG contains conflicting EXIF segments.")
            exif_seen = True
        elif kind not in _PNG_METADATA:
            raise UnsafeExport("PNG contains a chunk whose display effect is unsupported.")
        pos = end
        if kind == b"IEND" and b"IDAT" in kept and pos == len(data):
            return b"".join(pieces), kept
    raise UnsafeExport("PNG is incomplete or has data outside its image.")


def _strip_jpeg(data):
    """Preserve scan bytes; drop metadata even between scans."""
    if not data.startswith(b"\xff\xd8"):
        raise UnsafeExport("Invalid JPEG header.")
    pieces = [data[:2]]
    pos, in_scan, had_scan = 2, False, False
    exif_seen = False
    while pos < len(data):
        if in_scan:
            start = pos
            while True:
                marker_start = data.find(b"\xff", pos)
                if marker_start < 0:
                    raise UnsafeExport("JPEG scan has no end marker.")
                marker_pos = marker_start + 1
                while marker_pos < len(data) and data[marker_pos] == 0xFF:
                    marker_pos += 1
                if marker_pos >= len(data):
                    raise UnsafeExport("JPEG scan marker is incomplete.")
                marker = data[marker_pos]
                if marker == 0x00 or 0xD0 <= marker <= 0xD7:
                    pos = marker_pos + 1
                    continue
                pieces.append(data[start:marker_start])
                pos, in_scan = marker_start, False
                break
        if data[pos] != 0xFF:
            raise UnsafeExport("JPEG segment marker is invalid.")
        start = pos
        while pos < len(data) and data[pos] == 0xFF:
            pos += 1
        if pos >= len(data):
            break
        marker = data[pos]
        pos += 1
        if marker == 0xD9 and had_scan and pos == len(data):
            pieces.append(b"\xff\xd9")
            return b"".join(pieces)
        if pos + 2 > len(data):
            break
        length = int.from_bytes(data[pos : pos + 2], "big")
        end = pos + length
        if length < 2 or end > len(data):
            break
        payload = data[pos + 2 : end]
        if marker == 0xE0 and payload.startswith(b"JFIF\x00"):
            if len(payload) < 14 or payload[8:10] != payload[10:12]:
                raise UnsafeExport("JPEG pixel aspect ratio could not be preserved.")
            # Keep a standard square-pixel marker, not the source density or thumbnail.
            pieces.append(b"\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00")
        elif marker == 0xEE and len(payload) == 12 and payload.startswith(b"Adobe"):
            pieces.append(data[start:end])
        elif marker == 0xE1 and payload.startswith(b"Exif\x00\x00"):
            if exif_seen or had_scan:
                raise UnsafeExport("JPEG contains conflicting or late EXIF segments.")
            exif_seen = True
        elif marker == 0xE1 and (
            not payload.startswith(b"http://ns.adobe.com/xap/1.0/\0")
            or b"orientation" in payload.lower()
        ):
            raise UnsafeExport("JPEG has another possible source of orientation metadata.")
        elif 0xE0 <= marker <= 0xEF or marker == 0xFE:
            # ICC, alternate image containers and unrecognized display data
            # must not be silently discarded. Known personal metadata is removed.
            if marker not in (0xE1, 0xED, 0xFE) and not (
                marker == 0xE0 and payload.startswith(b"JFXX\x00")
            ):
                raise UnsafeExport("JPEG contains an unsupported application segment.")
        else:
            if marker in (0x00, 0x01, 0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
                raise UnsafeExport("JPEG contains an invalid stand-alone marker.")
            pieces.append(data[start:end])
        pos = end
        if marker == 0xDA:
            in_scan = had_scan = True
    raise UnsafeExport("JPEG is incomplete or has data outside its image.")


def _encode_upright(image, image_format, orientation, display):
    if image_format == "PNG" and (image.mode.startswith("I") or display & _PNG_COLOR):
        raise UnsafeExport("This PNG display mode cannot be normalized safely.")
    if image_format == "JPEG" and image.mode not in ("RGB", "L"):
        raise UnsafeExport("This JPEG display mode cannot be normalized safely.")
    converted = image.transpose(_TRANSPOSE[orientation])
    if (image_format == "PNG" and converted.mode not in ("RGB", "RGBA", "L", "LA")) or (
        image_format == "PNG" and "transparency" in converted.info
    ):
        converted = converted.convert("RGBA")
    # A fresh image does not inherit the source's EXIF, text, or thumbnails.
    clean = Image.frombytes(converted.mode, converted.size, converted.tobytes())
    out = io.BytesIO()
    options = {"quality": _JPEG_QUALITY, "subsampling": 0} if image_format == "JPEG" else {}
    clean.save(out, image_format, **options)
    return out.getvalue(), clean


def scrub_snapshot(data: bytes) -> ScrubbedImage:
    """Strip supported metadata; normalize non-upright JPEG/PNG copies only."""
    if data[4:8] == b"ftyp":
        if len(data) > MAX_EXPORT_BYTES:
            raise UnsafeExport("Image is empty or exceeds the export size limit.")
        try:
            return ScrubbedImage(scrub_heic(data), "HEIF", False)
        except UnsupportedHeic as exc:
            raise UnsafeExport(str(exc)) from exc
    image, image_format, orientation = _decode(data)
    stripped, display = _strip_png(data) if image_format == "PNG" else (_strip_jpeg(data), set())
    reencoded = orientation != 1
    data_out, expected = (
        _encode_upright(image, image_format, orientation, display)
        if reencoded
        else (stripped, image)
    )
    reread, actual_format, actual_orientation = _decode(data_out)
    if actual_format != image_format or actual_orientation != 1 or reread.size != expected.size:
        raise UnsafeExport("Scrubbed copy did not round-trip as intended.")
    if image_format == "PNG":
        audit, _ = _strip_png(data_out)
    else:
        audit = _strip_jpeg(data_out)
    # The second scan also catches an orientation tag with value 1 or empty EXIF.
    if audit != data_out:
        raise UnsafeExport("Scrubbed copy still contains unsupported metadata.")
    delta = ImageChops.difference(reread.convert("RGBA"), expected.convert("RGBA"))
    extrema = delta.getextrema()
    if not reencoded or image_format == "PNG":
        if any(hi for _, hi in extrema):
            raise UnsafeExport("Scrubbing would change the displayed image.")
    elif max(hi for _, hi in extrema) > 40 or max(ImageStat.Stat(delta).mean) > 4:
        # This is a conservative refusal check, not a claim of losslessness.
        raise UnsafeExport("JPEG re-encoding changed the displayed image too much.")
    return ScrubbedImage(data_out, image_format, reencoded)


def _new_copy_name(image_format):
    suffix = {"JPEG": "jpg", "PNG": "png", "HEIF": "heic"}.get(image_format)
    if not suffix:
        raise UnsafeExport("Export supports JPEG, PNG, and HEIC/HEIF only.")
    return f"scrubbed-{secrets.token_hex(12)}.{suffix}"


def write_new_copy(directory_fd: int, image: ScrubbedImage) -> str:
    """Publish a finished copy at a server-generated name, without replacement.

    The caller supplies an explicitly chosen open directory. No input or output
    pathname is accepted here. Sync the output before linking it at the final
    name exclusively, so partial output is never visible.
    """
    filename = _new_copy_name(image.format)
    try:
        os.stat(filename, dir_fd=directory_fd, follow_symlinks=False)
    except FileNotFoundError:
        pass
    else:
        raise FileExistsError(filename)
    staged = f".fotonervic-{secrets.token_hex(16)}.partial"
    os.mkdir(staged, 0o700, dir_fd=directory_fd)
    stage_fd = None
    try:
        stage_fd = os.open(
            staged, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory_fd
        )
        stat = os.fstat(stage_fd)
        if stat.st_uid != os.geteuid() or stat.st_mode & 0o077:
            raise UnsafeExport("A private staging folder is unavailable.")
        fd = os.open(
            "image", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=stage_fd
        )
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(image.data)
                handle.flush()
                os.fsync(handle.fileno())
            os.link(
                "image",
                filename,
                src_dir_fd=stage_fd,
                dst_dir_fd=directory_fd,
                follow_symlinks=False,
            )
        finally:
            os.unlink("image", dir_fd=stage_fd)
    finally:
        if stage_fd is not None:
            os.close(stage_fd)
        os.rmdir(staged, dir_fd=directory_fd)
    return filename
