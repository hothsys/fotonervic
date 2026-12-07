"""JPEG salvage: donor-table grafting and MCU remap."""

import io
import os
import struct
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from backend.formats import JPEG_EXTS

if TYPE_CHECKING:
    from PIL import Image

# MCUs per restart interval to try first when RSTs are present. The real
# interval lived in the lost header, so _pick_restart_interval tests candidates.
_DEFAULT_RESTART_INTERVAL = 4

# ─── JPEG salvage (donor-table grafting + MCU remap) ─────────────────────────


def _extract_donor_tables(data: bytes):
    """Extract DQT/DHT/SOF0/SOS segments from a JPEG, skipping APP segments."""
    pos = 2  # skip SOI
    pre_sos = []
    sos_segment = None
    sof_info = None  # (width, height, mcu_w, mcu_h)
    while pos < len(data) - 1:
        if data[pos] != 0xFF:
            pos += 1
            continue
        marker = data[pos + 1]
        if marker == 0xD9:
            break
        if marker == 0x00 or 0xD0 <= marker <= 0xD7:
            pos += 2
            continue
        if pos + 3 >= len(data):
            break
        seg_len = struct.unpack(">H", data[pos + 2 : pos + 4])[0]
        segment = data[pos : pos + 2 + seg_len]
        if 0xE0 <= marker <= 0xEF:
            pos += 2 + seg_len
            continue
        if marker == 0xC0:  # SOF0
            h = struct.unpack(">H", segment[5:7])[0]
            w = struct.unpack(">H", segment[7:9])[0]
            ncomp = segment[9]
            max_h = max_v = 1
            for c in range(ncomp):
                ci = 10 + c * 3
                sampling = segment[ci + 1]
                max_h = max(max_h, sampling >> 4)
                max_v = max(max_v, sampling & 0xF)
            sof_info = (w, h, max_h * 8, max_v * 8)
            pre_sos.append(segment)
        elif marker == 0xDA:  # SOS
            sos_segment = segment
            break
        else:
            pre_sos.append(segment)
        pos += 2 + seg_len
    return pre_sos, sos_segment, sof_info


def _find_donor(directory: str, damaged_path: str):
    """Find a valid JPEG in the same directory to use as table donor."""
    damaged_name = os.path.basename(damaged_path)
    candidates = []
    try:
        for fname in os.listdir(directory):
            if fname == damaged_name:
                continue
            ext = os.path.splitext(fname)[1].lower()
            if ext in JPEG_EXTS:
                candidates.append(os.path.join(directory, fname))
    except OSError:
        return None, None, None

    for cpath in sorted(candidates):
        try:
            with open(cpath, "rb") as f:
                header = f.read(2)
                if header != b"\xff\xd8":
                    continue
                f.seek(0)
                donor_data = f.read()
            pre_sos, sos_seg, sof_info = _extract_donor_tables(donor_data)
            if pre_sos and sos_seg and sof_info:
                return pre_sos, sos_seg, sof_info
        except (OSError, Exception):
            continue
    return None, None, None


@dataclass
class _DonorGraft:
    """Decoded image from donor-table grafting, with its geometry and RST counts."""

    image: "Image.Image"
    width: int
    height: int
    mcu_w: int
    mcu_h: int
    mcu_cols: int
    mcu_rows: int
    total_mcus: int
    rst_count: int
    first_rst_num: int
    has_rsts: bool
    restart_interval: int


def _decode_with_own_tables(
    damaged: bytes, zero_end: int, filepath: str
) -> tuple[bytes, str] | None:
    """Decode using the file's own tables, when only the header/SOI was lost.

    Returns (image_bytes, filename) on success, None when no own tables
    are found. Raises ValueError when own tables are found but the decode
    fails, so the caller does not fall through to donor grafting.
    """
    from PIL import Image, ImageFile

    # Scan for a main-image SOF0 (FF C0) followed eventually by SOS (FF DA).
    # If found, we just need to prepend SOI + the tables already in the file.
    own_tables_offset = -1
    remaining = damaged[zero_end:]
    for i in range(len(remaining) - 10):
        # Look for DHT or DQT marker that precedes a full-size SOF0
        if remaining[i] == 0xFF and remaining[i + 1] in (0xC4, 0xDB):
            # Scan ahead for SOF0 with large dimensions
            j = i
            found_sof = False
            while j < min(i + 2000, len(remaining) - 10):
                if remaining[j] == 0xFF and remaining[j + 1] == 0xC0:
                    seg_len = struct.unpack(">H", remaining[j + 2 : j + 4])[0]
                    if seg_len >= 11:
                        h = struct.unpack(">H", remaining[j + 5 : j + 7])[0]
                        w = struct.unpack(">H", remaining[j + 7 : j + 9])[0]
                        if w > 500 and h > 500:
                            own_tables_offset = zero_end + i
                            found_sof = True
                    break
                j += 1
            if found_sof:
                break

    if own_tables_offset <= 0:
        return None

    # File has its own tables: just prepend SOI and decode
    reconstructed = b"\xff\xd8" + damaged[own_tables_offset:]
    ImageFile.LOAD_TRUNCATED_IMAGES = True
    try:
        img = Image.open(io.BytesIO(reconstructed))
        img.load()
    except Exception as e:
        raise ValueError(f"Failed to decode with embedded tables: {e}") from e
    finally:
        ImageFile.LOAD_TRUNCATED_IMAGES = False

    out_buf = io.BytesIO()
    img.save(out_buf, "JPEG", quality=100, subsampling="4:2:0")
    out_buf.seek(0)
    stem = Path(filepath).stem
    suffix = Path(filepath).suffix
    return out_buf.read(), f"{stem}_salvaged{suffix}"


def _decode_graft(pre_sos, sos_seg, compressed_data: bytes, interval: int | None):
    """Decode donor tables + [DRI] + SOS + scan data. Raises ValueError on failure."""
    from PIL import Image, ImageFile

    # SOI + tables [+ DRI when the stream has RSTs] + SOS + data + EOI
    buf = bytearray(b"\xff\xd8")
    for seg in pre_sos:
        buf.extend(seg)
    if interval:
        buf.extend(b"\xff\xdd\x00\x04")
        buf.extend(struct.pack(">H", interval))
    buf.extend(sos_seg)
    buf.extend(compressed_data)
    buf.extend(b"\xff\xd9")

    ImageFile.LOAD_TRUNCATED_IMAGES = True
    try:
        img = Image.open(io.BytesIO(bytes(buf)))
        img.load()
    except Exception as e:
        raise ValueError(f"Failed to decode grafted image: {e}") from e
    finally:
        ImageFile.LOAD_TRUNCATED_IMAGES = False
    return img.copy()


def _restart_candidates(mcu_cols: int, total_mcus: int, rst_count: int) -> list[int]:
    """Restart intervals worth testing, default first, none that need more MCUs than exist."""
    wanted = [_DEFAULT_RESTART_INTERVAL, *range(1, 17), 32, 64, 128]
    wanted += [mcu_cols * k for k in (1, 2, 3, 4)] + [mcu_cols // 2]
    out: list[int] = []
    for r in wanted:
        # The surviving stream holds rst_count intervals, so rst_count * r <= total_mcus.
        if 1 <= r <= 0xFFFF and r not in out and r * rst_count <= total_mcus:
            out.append(r)
    return out


def _decode_quality(image: "Image.Image", mcu_h: int) -> tuple[int, float]:
    """(non-gray MCU rows from the top, mean neighbour-pixel difference over them).

    A stream decoded with the right restart interval is smooth; with the wrong
    one the blocks desync and come out as noise, so a lower difference is better.
    The salvage leaves unfilled MCUs flat gray, so those rows are not counted.
    """
    from PIL import ImageChops, ImageStat

    w, h = image.size
    rows = 0
    for mr in range((h + mcu_h - 1) // mcu_h - 1, -1, -1):
        strip = image.crop((0, mr * mcu_h, w, min(h, (mr + 1) * mcu_h)))
        if any(lo != hi for lo, hi in strip.getextrema()):
            rows = mr + 1
            break
    if rows == 0 or w < 2:
        return 0, float("inf")
    body = image.crop((0, 0, w, min(h, rows * mcu_h)))
    diff = ImageChops.difference(
        body.crop((0, 0, w - 1, body.height)), body.crop((1, 0, w, body.height))
    )
    return rows, sum(ImageStat.Stat(diff).mean)


def _pick_restart_interval(pre_sos, sos_seg, compressed_data, size, mcu_size, rst_count):
    """Decode with each candidate restart interval and keep the cleanest result.

    Returns (image, interval). Raises ValueError when no candidate decodes to
    the donor size.
    """
    img_w, img_h = size
    mcu_w, mcu_h = mcu_size
    mcu_cols = img_w // mcu_w
    total_mcus = mcu_cols * (img_h // mcu_h)
    results = []  # (rows, diff, interval, image) in candidate order
    last_error: ValueError | None = None
    for interval in _restart_candidates(mcu_cols, total_mcus, rst_count):
        try:
            image = _decode_graft(pre_sos, sos_seg, compressed_data, interval)
        except ValueError as e:
            last_error = e
            continue
        if image.size != (img_w, img_h):
            last_error = ValueError(
                f"Decoded size {image.size} does not match donor {img_w}x{img_h}"
            )
            continue
        rows, diff = _decode_quality(image, mcu_h)
        results.append((rows, diff, interval, image))
    if not results:
        raise last_error or ValueError("No restart interval produced a decodable image")
    # Most of the stream must decode; among those, the smoothest wins (ties keep candidate order).
    best_rows = max(r[0] for r in results)
    eligible = [r for r in results if r[0] == best_rows]
    _, _, interval, image = min(eligible, key=lambda r: r[1])
    return image, interval


def _graft_donor_tables(filepath: str, compressed_data: bytes) -> _DonorGraft:
    """Graft donor tables onto surviving scan data and decode it.

    Returns the decoded image plus the donor geometry and RST counts the
    MCU remap needs. Raises ValueError when no donor is found, the donor
    dimensions are invalid, or the grafted image fails to decode or does
    not match the donor size.
    """

    # Count RST markers in the surviving data
    rst_count = 0
    first_rst_num = -1
    for i in range(len(compressed_data) - 1):
        if compressed_data[i] == 0xFF and 0xD0 <= compressed_data[i + 1] <= 0xD7:
            if first_rst_num < 0:
                first_rst_num = compressed_data[i + 1] - 0xD0
            rst_count += 1

    has_rsts = rst_count >= 10

    # Find a donor JPEG in the same directory
    directory = os.path.dirname(filepath)
    pre_sos, sos_seg, sof_info = _find_donor(directory, filepath)
    if pre_sos is None:
        raise ValueError("No valid donor JPEG found in the same directory")

    img_w, img_h, mcu_w, mcu_h = sof_info
    mcu_cols = img_w // mcu_w
    mcu_rows = img_h // mcu_h
    total_mcus = mcu_rows * mcu_cols

    if total_mcus == 0:
        raise ValueError("Invalid image dimensions from donor")

    interval = _DEFAULT_RESTART_INTERVAL
    if has_rsts:
        decoded, interval = _pick_restart_interval(
            pre_sos, sos_seg, compressed_data, (img_w, img_h), (mcu_w, mcu_h), rst_count
        )
    else:
        decoded = _decode_graft(pre_sos, sos_seg, compressed_data, None)
        if decoded.size != (img_w, img_h):
            raise ValueError(f"Decoded size {decoded.size} does not match donor {img_w}x{img_h}")

    return _DonorGraft(
        image=decoded,
        width=img_w,
        height=img_h,
        mcu_w=mcu_w,
        mcu_h=mcu_h,
        mcu_cols=mcu_cols,
        mcu_rows=mcu_rows,
        total_mcus=total_mcus,
        rst_count=rst_count,
        first_rst_num=first_rst_num,
        has_rsts=has_rsts,
        restart_interval=interval,
    )


def _remap_mcus(graft: _DonorGraft) -> "Image.Image":
    """Remap decoded MCUs to their true positions using RST alignment.

    Detects the gray MCU rows at the bottom, aligns the restart markers
    to find the true MCU offset, remaps the blocks, and grays out the
    garbled MCUs at the start. Returns the remapped image.
    """
    from PIL import Image

    decoded = graft.image
    img_w, img_h = graft.width, graft.height
    mcu_w, mcu_h = graft.mcu_w, graft.mcu_h
    mcu_cols, mcu_rows = graft.mcu_cols, graft.mcu_rows
    total_mcus = graft.total_mcus
    rst_count, first_rst_num = graft.rst_count, graft.first_rst_num

    # Step 1: detect gray MCU rows at bottom → P_row
    try:
        pixels = list(decoded.get_flattened_data())
    except AttributeError:
        pixels = list(decoded.getdata())
    row_len = img_w
    first_gray_mcu_row = mcu_rows
    for mr in range(mcu_rows - 1, -1, -1):
        start = mr * mcu_h * row_len
        row = pixels[start : start + row_len]
        if len(set(row)) > 2:
            first_gray_mcu_row = mr + 1
            break
    P_row = mcu_rows - first_gray_mcu_row

    # Step 2: RST-marker alignment for exact P including column offset
    # Constraint: rst_count*DRI <= total_mcus-P <= rst_count*DRI + 2*DRI
    P = P_row * mcu_cols
    interval = graft.restart_interval
    rst_mcus = rst_count * interval
    P_min = max(0, total_mcus - rst_mcus - 2 * interval)
    P_max = total_mcus - rst_mcus
    candidates = []
    for P_col_try in range(mcu_cols):
        P_try = P_row * mcu_cols + P_col_try
        if P_try < P_min or P_try > P_max:
            continue
        for g in range(interval):
            total = P_try + g
            if total % interval == 0:
                n = total // interval
                if n % 8 == first_rst_num:
                    candidates.append(P_try)
                    break
    if candidates:
        center = (P_min + P_max) // 2
        P = min(candidates, key=lambda p: abs(p - center))

    if P < 0 or total_mcus <= P:
        P = max(0, P_row * mcu_cols)

    # Step 3: MCU-level remap
    output = Image.new("RGB", (img_w, img_h), (128, 128, 128))
    remap_count = min(total_mcus - P, total_mcus)

    for d_seq in range(remap_count):
        d_row = d_seq // mcu_cols
        d_col = d_seq % mcu_cols
        if d_row >= mcu_rows:
            break

        orig_seq = (P + d_seq) % total_mcus
        o_row = orig_seq // mcu_cols
        o_col = orig_seq % mcu_cols

        sx, sy = d_col * mcu_w, d_row * mcu_h
        dx, dy = o_col * mcu_w, o_row * mcu_h

        block = decoded.crop((sx, sy, sx + mcu_w, sy + mcu_h))
        output.paste(block, (dx, dy))

    # Gray out garbled MCUs (before first RST, bad DC predictor)
    garbled_count = 6
    for d_seq in range(garbled_count):
        orig_seq = (P + d_seq) % total_mcus
        o_row = orig_seq // mcu_cols
        o_col = orig_seq % mcu_cols
        dx, dy = o_col * mcu_w, o_row * mcu_h
        gray_block = Image.new("RGB", (mcu_w, mcu_h), (128, 128, 128))
        output.paste(gray_block, (dx, dy))

    return output


def salvage_jpeg(filepath: str):
    """Salvage a JPEG with missing SOI (leading zeros + surviving compressed data).

    Returns (image_bytes, filename) on success, raises ValueError on failure.
    """
    resolved = os.path.realpath(filepath)
    if not os.path.isfile(resolved):
        raise ValueError("Not a regular file")

    file_size = os.path.getsize(resolved)
    if file_size < 2048:
        raise ValueError("File too small to salvage")

    with open(resolved, "rb") as f:
        damaged = f.read()

    # Find where leading zeros end
    zero_end = 0
    for i in range(len(damaged)):
        if damaged[i] != 0:
            zero_end = i
            break
    else:
        raise ValueError("File is entirely zeros")

    compressed_data = damaged[zero_end:]
    if len(compressed_data) < 1024:
        raise ValueError("Not enough surviving data to salvage")

    own_tables = _decode_with_own_tables(damaged, zero_end, filepath)
    if own_tables is not None:
        return own_tables

    graft = _graft_donor_tables(filepath, compressed_data)
    # No-RST path: simple graft + decode, no MCU remap possible.
    # The decoded image is the best we can get. Content is at the top,
    # gray at the bottom. Save directly.
    output = _remap_mcus(graft) if graft.has_rsts else graft.image

    # Encode result
    out_buf = io.BytesIO()
    output.save(out_buf, "JPEG", quality=100, subsampling="4:2:0")
    out_buf.seek(0)

    stem = Path(filepath).stem
    suffix = Path(filepath).suffix
    filename = f"{stem}_salvaged{suffix}"
    return out_buf.read(), filename
