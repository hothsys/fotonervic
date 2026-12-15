"""Report-only metadata inspection for the metadata scrubber (#111).

First slice only: open a JPEG or PNG read-only, show the metadata it carries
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
from pathlib import Path

from backend.exif import extract_exif
from backend.formats import JPEG_EXTS, PNG_EXTS
from backend.integrity import check_integrity

# What the report does not cover. Stated in every report so the result is
# never read as a claim that a scrubbed copy would be anonymous.
LIMITS = [
    "Report only: nothing was written and no copy was made.",
    "A later scrub covers supported embedded metadata only. It does not "
    "cover the filename, extended attributes, or filesystem timestamps.",
    "Metadata outside the supported embedded segments listed here is not "
    "inventoried, so a scrubbed copy must not be described as anonymous.",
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


def _orientation_and_thumbnail(data: bytes):
    """(EXIF orientation, embedded thumbnail present) read with Pillow
    from the file bytes the caller already read. Orientation is reported
    as a value only: how a scrub export handles it is undecided. Best
    effort: (None, False) on error."""
    try:
        from PIL import Image

        with Image.open(io.BytesIO(data)) as img:
            exif = img.getexif()
            orientation = exif.get(0x0112)
            try:
                ifd1 = exif.get_ifd(1)  # IFD1 holds the embedded thumbnail
            except Exception:
                ifd1 = {}
            thumbnail = bool(ifd1.get(513) and ifd1.get(514))
            return orientation, thumbnail
    except Exception:
        return None, False


def inspect_metadata(filepath: str, data: bytes, allowed_roots) -> dict:
    """Read-only metadata report for one JPEG or PNG file.

    data is the file's bytes, read by the caller. Raises ValueError for
    other formats and for a path outside allowed_roots. The path is
    resolved and checked against allowed_roots here, at the boundary
    where it is handed to the existing metadata and integrity readers,
    so a symlink or ".." cannot step outside a scanned folder even if a
    caller forgets its own guard. A corrupted file still gets a report:
    its integrity result says so, export_ready is False, and a later
    export must produce no output for it. This function never writes to
    the source or anywhere else.
    """
    ext = Path(filepath).suffix.lower()
    if ext not in JPEG_EXTS and ext not in PNG_EXTS:
        raise ValueError("Metadata report supports JPEG and PNG only")
    resolved = Path(filepath).resolve()
    for root in allowed_roots:
        if resolved.is_relative_to(Path(root).resolve()):
            break
    else:
        raise ValueError("Path is outside the scanned folders")
    filepath = str(resolved)

    is_jpeg = ext in JPEG_EXTS
    containers = _jpeg_segments(data) if is_jpeg else _png_chunks(data)
    # filepath was resolved and checked against allowed_roots above, at
    # this boundary; tests cover outside, symlink, and ".." rejection.
    fields = extract_exif(filepath)  # codeql[py/path-injection]
    integrity = check_integrity(filepath)  # codeql[py/path-injection]
    orientation, thumbnail = _orientation_and_thumbnail(data)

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
                "scrub": "undecided",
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
        "format": "JPEG" if is_jpeg else "PNG",
        "file_size": len(data),
        "read_only": True,
        "integrity": integrity["integrity"],
        "integrity_reason": integrity["integrity_reason"],
        # Only a file that passed the integrity check may be exported by a
        # later slice. Corrupted or uncertain input produces no output.
        "export_ready": integrity["integrity"] == "ok",
        "metadata_source": fields.get("metadata_source"),
        "has_exif": bool(fields.get("has_exif")),
        "has_gps": fields.get("gps_lat") is not None,
        "has_embedded_thumbnail": thumbnail,
        "orientation": orientation,
        "fields": table,
        "containers": containers,
        "would_remove": [f"{c['name']} ({c['kind']}, {c['bytes']} bytes)" for c in removable],
        "would_keep": [
            "Image data, unchanged",
            "Display data such as the ICC profile, so the copy still displays as the original does",
        ],
        "limits": LIMITS,
    }
