"""Report-only metadata inspection for the metadata scrubber (#111).

Open a JPEG, PNG, or HEIC/HEIF photo read-only, show the metadata it carries
and its integrity result, and state what a later scrub export would remove.
Nothing here writes: there is no output path, no export, and no in-place
option. The source is only ever opened "rb".

Export acceptance criteria for the follow-up slice (not implemented here):
export always creates a new file; a destination that already exists or
resolves back to the input stops the export without writing; a corrupted or
uncertain input produces no output; the copy is verified by reading it back,
including that no EXIF thumbnail or GPS data remains.
"""

import io
import os
import secrets
import stat
import threading
import time
from collections import deque
from pathlib import Path

from backend.exif import _exif_dirs, _exif_fields, _extract_pillow_exif
from backend.export_destination import _open_absolute_folder
from backend.formats import HEIC_EXTS, JPEG_EXTS, PNG_EXTS
from backend.integrity.heic import _heif_structure_issue, _parse_heif_structure_stream
from backend.pilflag import flag_lock

# The whole report comes from one in-memory snapshot, so its size is capped.
# A larger file fails closed instead of being reopened by path-based readers.
MAX_REPORT_BYTES = 256 * 1024 * 1024
MAX_HEIF_REPORT_PIXELS = 64_000_000
_REPORT_EXTS = JPEG_EXTS | PNG_EXTS | HEIC_EXTS
_SUPPORTED_FORMATS = "JPEG, PNG, and HEIC/HEIF"

# What the report does not cover. Stated in every report so the result is
# never read as a claim that a scrubbed copy would be anonymous.
LIMITS = [
    "Report only: nothing was written and no copy was made.",
    "A later scrub covers supported embedded metadata only. It does not "
    "cover the filename, extended attributes, or filesystem timestamps.",
    "Metadata outside the supported embedded segments listed here is not "
    "inventoried, so a scrubbed copy must not be described as anonymous.",
    "Fields come from the built-in reader on one checked snapshot. "
    "Readers that would reopen the file by name are not used.",
    "How a scrub export handles orientation is undecided: keeping the "
    "orientation value and baking it into the pixels are different "
    "guarantees, and this report does not settle that policy.",
]

# JPEG header segments a scrub would remove by default: EXIF and XMP live in
# APP1, Photoshop/IPTC in APP13, and free text in COM. APP0 (JFIF), APP2
# (ICC profile) and APP14 (Adobe colour transform) are kept: they describe
# how to display the pixels, not who took the photo.
_JPEG_REMOVABLE = {0xE1, 0xED, 0xFE}
_JPEG_KINDS = {
    0xE0: "JFIF header",
    0xE1: "EXIF or XMP",
    0xE2: "ICC profile",
    0xED: "Photoshop / IPTC",
    0xEE: "Adobe colour transform",
    0xFE: "Comment",
}

# PNG chunks a scrub would remove by default. Image and display chunks
# (IHDR, PLTE, IDAT, IEND, iCCP, gAMA, cHRM, sRGB, pHYs, tRNS) are kept.
_PNG_REMOVABLE = {"eXIf", "tEXt", "iTXt", "zTXt", "tIME"}
_PNG_KINDS = {
    "eXIf": "EXIF",
    "tEXt": "Text",
    "iTXt": "International text",
    "zTXt": "Compressed text",
    "tIME": "Last modified time",
    "iCCP": "ICC profile",
}

# (extract_exif key, label, category) rows for the plain metadata table.
_FIELD_ROWS = [
    ("make", "Camera make", "device"),
    ("model", "Camera model", "device"),
    ("lens", "Lens", "device"),
    ("date", "Capture date", "date"),
    ("iso", "ISO", "camera settings"),
    ("aperture", "Aperture", "camera settings"),
    ("shutter", "Shutter speed", "camera settings"),
    ("focal_length", "Focal length", "camera settings"),
    ("flash", "Flash fired", "camera settings"),
]


def _jpeg_segments(data: bytes) -> list:
    """Header segments of a JPEG, up to the scan data. Best effort on a
    damaged file: stop at the first segment that does not parse."""
    segments = []
    if data[:2] != b"\xff\xd8":
        return segments
    pos = 2
    while pos + 4 <= len(data):
        if data[pos] != 0xFF:
            break
        marker = data[pos + 1]
        if marker in (0xD8, 0xD9, 0x01) or 0xD0 <= marker <= 0xD7:
            pos += 2  # standalone markers carry no length
            continue
        length = int.from_bytes(data[pos + 2 : pos + 4], "big")
        if length < 2 or pos + 2 + length > len(data):
            break
        payload = data[pos + 4 : pos + 2 + length]
        if marker == 0xDA:  # Start of scan: image data follows, stop here
            break
        if 0xE0 <= marker <= 0xEF or marker == 0xFE:
            kind = _JPEG_KINDS.get(marker, f"Application segment APP{marker - 0xE0}")
            if marker == 0xE1 and payload.startswith(b"Exif\x00\x00"):
                kind = "EXIF (may include an embedded thumbnail)"
            elif marker == 0xE1 and payload.startswith(b"http://ns.adobe.com/xap/1.0/"):
                kind = "XMP"
            segments.append(
                {
                    "name": "COM" if marker == 0xFE else f"APP{marker - 0xE0}",
                    "kind": kind,
                    "bytes": length + 2,
                    "removable": marker in _JPEG_REMOVABLE,
                }
            )
        pos += 2 + length
    return segments


def _png_text_detail(chunk_type: str, payload: bytes) -> str | None:
    """'Keyword: value' for a PNG text chunk, value capped and only when it
    is plain printable text. zTXt values stay compressed, so keyword only."""
    keyword, _, rest = payload.partition(b"\x00")
    if not keyword:
        return None
    name = keyword.decode("latin-1", "replace")
    if chunk_type == "zTXt" or not rest:
        return name
    if chunk_type == "iTXt":
        # keyword, compression flag, compression method, language, translated
        # keyword, then the text: skip the four NUL-terminated/flag fields.
        parts = rest.split(b"\x00", 3)
        if len(parts) < 4 or parts[0][:1] != b"\x00":
            return name
        rest = parts[3]
    value = rest.decode("utf-8", "replace").strip()
    if not value or not value.isprintable():
        return name
    return f"{name}: {value[:80]}"


def _png_chunks(data: bytes) -> list:
    """Chunks of a PNG. Best effort on a damaged file: stop at the first
    chunk that does not parse."""
    chunks = []
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        return chunks
    pos = 8
    while pos + 8 <= len(data):
        length = int.from_bytes(data[pos : pos + 4], "big")
        chunk_type = data[pos + 4 : pos + 8].decode("latin-1", "replace")
        end = pos + 8 + length + 4  # data plus CRC
        if end > len(data):
            break
        if chunk_type != "IDAT":  # image data, not metadata
            entry = {
                "name": chunk_type,
                "kind": _PNG_KINDS.get(chunk_type, "Display or image chunk"),
                "bytes": length + 12,
                "removable": chunk_type in _PNG_REMOVABLE,
            }
            if chunk_type in ("tEXt", "iTXt", "zTXt"):
                entry["detail"] = _png_text_detail(chunk_type, data[pos + 8 : pos + 8 + length])
            chunks.append(entry)
        if chunk_type == "IEND":
            break
        pos = end
    return chunks


def _read_checked_snapshot(filepath: str, allowed_roots) -> tuple[str, bytes, tuple]:
    """Single checked read of a supported photo under a scanned root.

    The requested name is resolved only to choose the scanned root and the
    relative components. The file itself is then reached by opening each
    directory component relative to the previous descriptor with
    O_NOFOLLOW, and the final component the same way, so a symlink, a
    directory, a FIFO, or another non-regular file fails closed. The
    returned bytes are the immutable snapshot every report field uses;
    nothing downstream reopens the name.
    """
    ext = Path(filepath).suffix.lower()
    if ext not in _REPORT_EXTS:
        raise ValueError(f"Metadata report supports {_SUPPORTED_FORMATS} only")
    if not os.path.isabs(filepath):
        raise ValueError("Path is outside the scanned folders")
    # Resolve only the parent: resolving the final component would hide a
    # symlink there, and the checked open below must reject it.
    parent = Path(os.path.realpath(os.path.dirname(filepath)))
    name = os.path.basename(filepath)
    if name in ("", ".", ".."):
        raise ValueError(f"Metadata report supports {_SUPPORTED_FORMATS} only")
    roots = sorted(
        {Path(os.path.realpath(root)) for root in allowed_roots},
        key=lambda root: len(root.parts),
        reverse=True,
    )
    for root in roots:
        if parent == root or parent.is_relative_to(root):
            break
    else:
        raise ValueError("Path is outside the scanned folders")
    resolved = parent / name

    # Reuse the export folder opener: each directory component is opened
    # relative to the previous descriptor, never following a link.
    with _open_absolute_folder(str(parent)) as dir_fd:
        flags = os.O_RDONLY | os.O_NOFOLLOW
        if hasattr(os, "O_CLOEXEC"):
            flags |= os.O_CLOEXEC
        if hasattr(os, "O_NONBLOCK"):
            flags |= os.O_NONBLOCK
        try:
            fd = os.open(name, flags, dir_fd=dir_fd)
        except FileNotFoundError:
            raise
        except OSError as exc:
            raise ValueError(
                f"Metadata report supports regular {_SUPPORTED_FORMATS} files only"
            ) from exc
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode):
            raise ValueError(f"Metadata report supports regular {_SUPPORTED_FORMATS} files only")
        if before.st_size > MAX_REPORT_BYTES:
            raise ValueError("Photo is too large for a metadata report")
        chunks = []
        remaining = before.st_size + 1
        while remaining > 0:
            chunk = os.read(fd, min(1024 * 1024, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        data = b"".join(chunks)
        after = os.fstat(fd)
        identity = ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns")
        if len(data) != before.st_size or any(
            getattr(before, name) != getattr(after, name) for name in identity
        ):
            raise ValueError("Photo changed while it was being read; try again")
        return str(resolved), data, tuple(getattr(before, name) for name in identity)
    finally:
        os.close(fd)


def _snapshot_fields(data: bytes, is_jpeg: bool):
    """(fields, orientation, thumbnail) from the snapshot bytes only.

    The built-in Pillow reader works on BytesIO. ExifTool and the other
    path-based readers are deliberately not used: they would reopen the
    name and could read a different file than the checked snapshot.
    """
    fields = {"has_exif": False, "width": None, "height": None}
    orientation = None
    thumbnail = False
    try:
        from PIL import Image

        with Image.open(io.BytesIO(data)) as img:
            if img.format != ("JPEG" if is_jpeg else "PNG"):
                return fields, orientation, thumbnail
            fields.update(_extract_pillow_exif(img))
            width, height = img.size
            exif = img.getexif()
            orientation = exif.get(0x0112)
            if orientation in (5, 6, 7, 8):
                width, height = height, width
            fields["width"], fields["height"] = width, height
            try:
                ifd1 = exif.get_ifd(1)  # IFD1 holds the embedded thumbnail
            except Exception:
                ifd1 = {}
            thumbnail = bool(ifd1.get(513) and ifd1.get(514))
    except Exception:
        return {"has_exif": False, "width": None, "height": None}, None, False
    return fields, orientation, thumbnail


def _snapshot_integrity(data: bytes, is_jpeg: bool) -> dict:
    """Integrity result for the snapshot bytes, mirroring the JPEG/PNG
    checks without reopening the file by name."""
    if not data:
        return {"integrity": "empty", "integrity_reason": "File is empty (0 bytes)"}
    if is_jpeg:
        if len(data) < 4:
            return {
                "integrity": "corrupt",
                "integrity_reason": f"File too small to be valid JPEG ({len(data)} bytes)",
            }
        if data[:2] != b"\xff\xd8":
            return {
                "integrity": "corrupt",
                "integrity_reason": "Missing JPEG SOI marker; not a valid JPEG file",
            }
        has_exif = b"Exif\x00\x00" in data[2:2050]
        has_sos = b"\xff\xda" in data[:65536]
        if has_exif and not has_sos:
            return {
                "integrity": "exif_only",
                "integrity_reason": "File contains EXIF/metadata but no image scan data, so "
                "image content was not recovered",
            }
        if not has_sos:
            return {
                "integrity": "partial",
                "integrity_reason": "No image scan data (SOS marker) found; image may be a bare header",
            }
    else:
        if len(data) < 8:
            return {
                "integrity": "corrupt",
                "integrity_reason": f"File too small to be valid PNG ({len(data)} bytes)",
            }
        if data[:8] != b"\x89PNG\r\n\x1a\n":
            return {"integrity": "corrupt", "integrity_reason": "Invalid PNG signature bytes"}
        if data[12:16] != b"IHDR":
            return {
                "integrity": "corrupt",
                "integrity_reason": f"First PNG chunk is not IHDR (got {data[12:16]!r})",
            }
        if b"IEND" not in data[-20:]:
            return {
                "integrity": "partial",
                "integrity_reason": "Missing PNG IEND chunk, so the file is truncated "
                "(image data incomplete)",
            }
    # Full Pillow decode of the same snapshot is the definitive test. The
    # shared lock keeps a concurrent truncated-images section from turning
    # this strict decode lenient.
    try:
        from PIL import Image, ImageFile

        with flag_lock:
            if ImageFile.LOAD_TRUNCATED_IMAGES:
                return {
                    "integrity": "error",
                    "integrity_reason": "A strict image check is unavailable",
                }
            with Image.open(io.BytesIO(data)) as img:
                if img.format != ("JPEG" if is_jpeg else "PNG"):
                    return {
                        "integrity": "corrupt",
                        "integrity_reason": "Image format does not match its file extension",
                    }
                img.load()
        return {"integrity": "ok", "integrity_reason": None}
    except Exception as e:
        err = str(e)
        if (
            "truncated" in err.lower()
            or "incomplete" in err.lower()
            or (not is_jpeg and "decompression" in err.lower())
        ):
            label = "Image data is truncated" if is_jpeg else "PNG data truncated or corrupt"
            return {"integrity": "partial", "integrity_reason": f"{label}: {err}"}
        return {"integrity": "corrupt", "integrity_reason": f"Decode error: {err}"}


_HEIF_LIMITS = [
    "A HEIC/HEIF export blanks EXIF and XMP without re-encoding, keeps the orientation value, "
    "and refuses layouts it does not know.",
    "Reports list EXIF and XMP from the primary image. XMP values and metadata in secondary images, "
    "auxiliary data, and other container items are not inventoried.",
    "The integrity result checks container bounds and decodes the primary image, not every image.",
]


def _open_heif_snapshot(data):
    from pillow_heif import open_heif

    return open_heif(io.BytesIO(data))


def _heif_snapshot(data):
    """Inspect and check the primary HEIF image without reopening a path."""
    from PIL import Image

    fields = {"has_exif": False, "width": None, "height": None}
    orientation = None
    thumbnail = False
    containers = []

    def unavailable(status, reason):
        return fields, orientation, thumbnail, containers, status, reason, False

    if not data:
        return unavailable("empty", "File is empty (0 bytes)")
    try:
        structure = _parse_heif_structure_stream(io.BytesIO(data), len(data))
    except Exception:
        return unavailable("corrupt", "The HEIC/HEIF container could not be read.")
    if structure is None:
        return unavailable("corrupt", "No valid HEIF/HEIC container structure (missing ftyp box)")
    if issue := _heif_structure_issue(structure, len(data)):
        return unavailable(*issue)
    try:
        photo = _open_heif_snapshot(data)
    except ImportError:
        return unavailable("unsupported", "HEIC/HEIF metadata reading requires pillow-heif.")
    except Exception:
        return unavailable("corrupt", "The HEIC/HEIF container could not be read.")
    if photo.mimetype not in {
        "image/heic",
        "image/heif",
        "image/heic-sequence",
        "image/heif-sequence",
    }:
        return unavailable("corrupt", "Image format does not match its HEIC/HEIF file extension.")

    info = photo.info
    width, height = photo.size
    exif_bytes, xmp = info.get("exif"), info.get("xmp")
    for name, label, payload, removable in (
        ("EXIF", "EXIF (may include an embedded thumbnail)", exif_bytes, True),
        ("XMP", "XMP", xmp, True),
        ("ICC", "ICC profile", info.get("icc_profile"), False),
    ):
        if payload:
            containers.append(
                {"name": name, "kind": label, "bytes": len(payload), "removable": removable}
            )
    metadata_available = True
    if exif_bytes:
        fields["has_exif"] = True
        try:
            exif = Image.Exif()
            exif.load(exif_bytes)
            fields.update(_exif_fields(*_exif_dirs(exif)))
            orientation = exif.get(0x0112)
            if not structure["has_transform"] and orientation in (5, 6, 7, 8):
                width, height = height, width
            ifd1 = exif.get_ifd(1)
            thumbnail = bool(ifd1.get(513) and ifd1.get(514))
        except Exception:
            metadata_available = False
    fields["width"], fields["height"] = width, height
    status, reason = "ok", None
    if width * height > MAX_HEIF_REPORT_PIXELS:
        status, reason = "unsupported", "The primary HEIC/HEIF image is too large to decode."
    else:
        try:
            _ = photo.data  # Decode the primary image with libheif, from the checked bytes.
        except Exception:
            status, reason = "corrupt", "The primary HEIC/HEIF image could not be decoded."
    return fields, orientation, thumbnail, containers, status, reason, metadata_available


def inspect_metadata(filepath: str, allowed_roots, expected_identity=None) -> dict:
    """Read-only metadata report for one JPEG, PNG, or HEIC/HEIF file.

    One checked read (see _read_checked_snapshot) produces an immutable
    snapshot; containers, fields, orientation, thumbnail, and integrity
    all come from those same bytes, and no reader reopens the name. A
    corrupted file still gets a report: its integrity result says so,
    export_ready is False, and a later export must produce no output for
    it. This function never writes to the source or anywhere else.
    """
    filepath, data, identity = _read_checked_snapshot(filepath, allowed_roots)
    if expected_identity is not None and identity != tuple(expected_identity):
        raise ValueError("Photo changed since the scan; run Exif Info again")
    ext = Path(filepath).suffix.lower()
    is_heif = ext in HEIC_EXTS
    is_jpeg = ext in JPEG_EXTS
    metadata_available = True
    if is_heif:
        fields, orientation, thumbnail, containers, status, reason, metadata_available = (
            _heif_snapshot(data)
        )
    else:
        containers = _jpeg_segments(data) if is_jpeg else _png_chunks(data)
        fields, orientation, thumbnail = _snapshot_fields(data, is_jpeg)
        integrity = _snapshot_integrity(data, is_jpeg)
        status, reason = integrity["integrity"], integrity["integrity_reason"]

    table = []
    if fields.get("gps_lat") is not None and fields.get("gps_lng") is not None:
        table.append(
            {
                "field": "Location (GPS)",
                "value": f"{fields['gps_lat']}, {fields['gps_lng']}",
                "category": "location",
                "removable": True,
                "scrub": "remove",
            }
        )
    for key, label, category in _FIELD_ROWS:
        value = fields.get(key)
        if value is not None:
            table.append(
                {
                    "field": label,
                    "value": value,
                    "category": category,
                    "removable": True,
                    "scrub": "remove",
                }
            )
    if orientation not in (None, 1):
        table.append(
            {
                "field": "Orientation",
                "value": orientation,
                "category": "display",
                "removable": False,
                "scrub": "keep" if is_heif else "undecided",
            }
        )
    if fields.get("width") and fields.get("height"):
        table.append(
            {
                "field": "Dimensions",
                "value": f"{fields['width']} x {fields['height']}",
                "category": "display",
                "removable": False,
                "scrub": "keep",
            }
        )

    removable = [c for c in containers if c["removable"]]
    return {
        "path": filepath,
        "filename": Path(filepath).name,
        "format": "HEIC/HEIF" if is_heif else "JPEG" if is_jpeg else "PNG",
        "file_size": len(data),
        "read_only": True,
        "integrity": status,
        "integrity_reason": reason,
        "export_supported": True,
        "export_ready": status == "ok",
        "metadata_available": metadata_available,
        "metadata_source": "built-in" if fields.get("has_exif") else None,
        "has_exif": bool(fields.get("has_exif")),
        "has_gps": fields.get("gps_lat") is not None,
        "has_embedded_thumbnail": thumbnail,
        "orientation": orientation,
        "fields": table,
        "containers": containers,
        "would_remove": [f"{c['name']} ({c['kind']}, {c['bytes']} bytes)" for c in removable],
        "would_keep": [
            "Image data" if is_heif else "Image data, unchanged",
            "Display data such as the ICC profile, so the copy still displays as the original does",
        ],
        "limits": LIMITS[:-1] + _HEIF_LIMITS if is_heif else LIMITS,
    }


_SELECTION_SECONDS = 2 * 60 * 60
_MAX_SELECTIONS = 4096


class ReportSelections:
    """Short-lived capabilities for supported images found by an Exif scan.

    The report route accepts only a token issued here, never a caller
    supplied path. Each token is bound to the file identity recorded at
    scan time, and the checked read must match it, so a replaced file
    fails closed instead of being reported. Selections from the current
    scan are never evicted to make room, however large the scan: only
    expired selections and selections from earlier scans are dropped,
    so every card the scan renders keeps a live token.
    """

    def __init__(self):
        self._lock = threading.Lock()
        # Active-scan selections live apart from older scans' selections,
        # so registering a card never walks the active scan to find
        # something evictable or expired. Both dicts keep insertion
        # order, and _expiry is a queue of (expiry, token) in the same
        # order: every selection gets the same lifetime from a monotonic
        # clock, so expiry order is registration order. Pruning and
        # eviction therefore touch only entries that actually leave,
        # which keeps remember() O(1) amortized however large the
        # active scan grows past _MAX_SELECTIONS.
        self._active = {}
        self._older = {}
        self._expiry = deque()
        self._scan = 0

    def begin_scan(self):
        with self._lock:
            # The previous scan's selections become older selections.
            # Each token moves once in its life, so this stays linear
            # in total registrations, not in scan size per file.
            self._older.update(self._active)
            self._active.clear()
            self._scan += 1
            return self._scan

    def _prune_expired(self, now):
        """Drop expired selections from the front of the expiry queue.

        Caller holds the lock. Only entries that have expired (or were
        already evicted) are touched; live entries are never scanned.
        """
        while self._expiry and self._expiry[0][0] <= now:
            _, token = self._expiry.popleft()
            self._active.pop(token, None)
            self._older.pop(token, None)

    def remember(self, filepath: str, scan=None):
        ext = Path(filepath).suffix.lower()
        if ext not in _REPORT_EXTS:
            return None
        parent = Path(os.path.realpath(os.path.dirname(filepath)))
        name = os.path.basename(filepath)
        try:
            with _open_absolute_folder(str(parent)) as dir_fd:
                info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        except (OSError, ValueError):
            return None
        if not stat.S_ISREG(info.st_mode):
            return None
        identity = (
            info.st_dev,
            info.st_ino,
            info.st_size,
            info.st_mtime_ns,
            info.st_ctime_ns,
        )
        token = secrets.token_urlsafe(24)
        with self._lock:
            # Read the clock under the lock so expiry-queue order always
            # matches registration order.
            now = time.monotonic()
            self._prune_expired(now)
            # Make room by dropping the oldest older-scan selections.
            # Active-scan selections are never evicted, however far past
            # the limit the scan runs, and finding a victim never scans
            # them: the oldest older entry is the front of _older.
            while len(self._active) + len(self._older) >= _MAX_SELECTIONS and self._older:
                self._older.pop(next(iter(self._older)))
            selection = (str(parent / name), identity, now + _SELECTION_SECONDS)
            if scan is None or scan == self._scan:
                self._active[token] = selection
            else:
                # A superseded scan still registering keeps its cards in
                # older storage, behind every earlier selection, so
                # eviction reaches them only after genuinely older ones.
                self._older[token] = selection
            self._expiry.append((selection[2], token))
        return token

    def claim(self, token: str):
        if not token or len(token) > 64:
            return None
        with self._lock:
            self._prune_expired(time.monotonic())
            selection = self._active.get(token)
            if selection is None:
                selection = self._older.get(token)
        if selection is None:
            return None
        return selection[0], selection[1]
