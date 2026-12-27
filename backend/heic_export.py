"""Scrubbed HEIC/HEIF copy: blank the metadata in place, never re-encode.

The copy is the source bytes with the same length and layout. Only the EXIF and
XMP item data, padding, and bytes nothing refers to are overwritten, so the
coded images, colour profile, rotation, and HDR gain map stay as they were.
Anything this module does not understand is refused.
"""

import io
import re
import struct
from xml.parsers import expat

from PIL import Image

from backend.integrity.heic import _heif_structure_issue, _parse_heif_structure_stream

_MAX_PIXELS = 64_000_000
_MAX_ITEMS = 4096
_BRANDS = {b"heic", b"heix", b"heim", b"heis", b"mif1", b"msf1", b"heif", b"avif"}
_TOP_BOXES = {b"ftyp", b"meta", b"mdat", b"free", b"skip"}
_META_BOXES = {
    b"hdlr", b"dinf", b"pitm", b"iloc", b"iinf", b"iref", b"iprp", b"idat", b"grpl", b"free"
}  # fmt: skip
_PROPERTIES = {
    b"ispe", b"pixi", b"colr", b"hvcC", b"av1C", b"irot", b"imir", b"clap", b"pasp",
    b"auxC", b"clli", b"mdcv", b"cclv", b"amve", b"rloc", b"lsel", b"a1op", b"a1lx",
}  # fmt: skip
_IMAGE_ITEMS = {b"hvc1", b"av01", b"grid", b"iden", b"iovl", b"tmap"}
# XMP kept on an auxiliary image: what an HDR gain map needs to display.
_TECHNICAL_XMP = {
    "adobe:ns:meta/",
    "http://www.w3.org/1999/02/22-rdf-syntax-ns#",
    "http://ns.apple.com/HDRGainMap/1.0/",
    "http://ns.apple.com/pixeldatainfo/1.0/",
    "http://ns.adobe.com/hdr-gain-map/1.0/",
}
_EMPTY_XMP = b'<x:xmpmeta xmlns:x="adobe:ns:meta/"/>'
_ORIENTATION = 274
_XMP_ORIENTATION = re.compile(rb"tiff:Orientation(?:\s*=\s*[\"']|>)\s*([0-9]+)")


class UnsupportedHeic(ValueError):
    """This HEIC/HEIF file cannot produce a verified scrubbed copy."""


def _refuse(reason="This HEIC/HEIF layout is not supported, so no copy was made."):
    raise UnsupportedHeic(reason)


def _uint(data, pos, size, end):
    if pos + size > end:
        _refuse()
    return int.from_bytes(data[pos : pos + size], "big")


def _boxes(data, start, end):
    """(type, box start, payload start, box end) for boxes that exactly fill the range."""
    pos = start
    while pos < end:
        size = _uint(data, pos, 4, end)
        kind = data[pos + 4 : pos + 8]
        header = 8
        if size == 1:
            size, header = _uint(data, pos + 8, 8, end), 16
        elif size == 0:
            size = end - pos
        if size < header or pos + size > end:
            _refuse()
        yield kind, pos, pos + header, pos + size
        pos += size


def _items(data, start, end):
    """{item id: (type, content type)} from an 'iinf' box."""
    version = _uint(data, start, 1, end)
    first = start + (6 if version == 0 else 8)
    items = {}
    for kind, _, pos, stop in _boxes(data, first, end):
        version = _uint(data, pos, 1, stop)
        if kind != b"infe" or version not in (2, 3):
            _refuse()
        width = 2 if version == 2 else 4
        item_id = _uint(data, pos + 4, width, stop)
        pos += 4 + width
        if _uint(data, pos, 2, stop):
            _refuse("This HEIC/HEIF file has protected content.")
        item_type = data[pos + 2 : pos + 6]
        strings = data[pos + 6 : stop].split(b"\0")
        content_type = strings[1] if item_type == b"mime" and len(strings) > 1 else b""
        # Item names are free text; the only ones expected are empty or generic.
        if strings[0] not in (b"", b"Exif", b"XMP") or item_id in items:
            _refuse()
        if item_type == b"mime":
            if content_type != b"application/rdf+xml" or any(strings[2:]):
                _refuse()
        elif item_type not in _IMAGE_ITEMS | {b"Exif"}:
            _refuse()
        items[item_id] = (item_type, content_type)
    if not items or len(items) > _MAX_ITEMS:
        _refuse()
    return items


def _locations(data, start, end):
    """{item id: (construction method, [(offset, length)])} from an 'iloc' box."""
    version = _uint(data, start, 1, end)
    if version > 2:
        _refuse()
    sizes = _uint(data, start + 4, 2, end)
    offset_size, length_size = sizes >> 12, (sizes >> 8) & 15
    base_size, index_size = (sizes >> 4) & 15, sizes & 15 if version else 0
    id_size = 4 if version == 2 else 2
    count = _uint(data, start + 6, id_size, end)
    pos = start + 6 + id_size
    result = {}
    if count > _MAX_ITEMS:
        _refuse()
    for _ in range(count):
        item_id = _uint(data, pos, id_size, end)
        pos += id_size
        method = 0
        if version:
            method = _uint(data, pos, 2, end) & 15
            pos += 2
        if _uint(data, pos, 2, end) or method > 1:  # data in another file or item
            _refuse()
        base = _uint(data, pos + 2, base_size, end)
        pos += 2 + base_size
        extents = []
        for _ in range(_uint(data, pos, 2, end)):
            pos += index_size
            offset = _uint(data, pos + 2, offset_size, end)
            length = _uint(data, pos + 2 + offset_size, length_size, end)
            pos += offset_size + length_size
            if not length:
                _refuse()
            extents.append((base + offset, length))
        pos += 2
        if item_id in result:
            _refuse()
        result[item_id] = (method, extents)
    return result


def _references(data, start, end):
    """{item id: set of items it describes ('cdsc')} from an 'iref' box."""
    width = 2 if _uint(data, start, 1, end) == 0 else 4
    described = {}
    for kind, _, pos, stop in _boxes(data, start + 4, end):
        source = _uint(data, pos, width, stop)
        pos += width
        count = _uint(data, pos, 2, stop)
        targets = {_uint(data, pos + 2 + i * width, width, stop) for i in range(count)}
        if kind == b"cdsc":
            described.setdefault(source, set()).update(targets)
    return described


def _parse(data):
    """The pieces of the container needed to blank it, refusing anything else."""
    top = list(_boxes(data, 0, len(data)))
    if not top or top[0][0] != b"ftyp" or any(box[0] not in _TOP_BOXES for box in top):
        _refuse()
    if data[top[0][2] : top[0][2] + 4] not in _BRANDS:
        _refuse()
    metas = [box for box in top if box[0] == b"meta"]
    if len(metas) != 1:
        _refuse()
    _, _, start, end = metas[0]
    children = {}
    padding = [(p, e) for kind, _, p, e in top if kind in (b"free", b"skip")]
    for kind, _, pos, stop in _boxes(data, start + 4, end):
        if kind not in _META_BOXES or (kind in children and kind != b"free"):
            _refuse()
        children[kind] = (pos, stop)
        if kind == b"free":
            padding.append((pos, stop))
    if not {b"pitm", b"iloc", b"iinf", b"iprp"} <= set(children):
        _refuse()
    for kind, _, pos, stop in _boxes(data, *children[b"iprp"]):
        if kind == b"ipco":
            if any(box[0] not in _PROPERTIES for box in _boxes(data, pos, stop)):
                _refuse("This HEIC/HEIF file has a property the app does not know.")
        elif kind != b"ipma":
            _refuse()
    pos, stop = children[b"pitm"]
    primary = _uint(data, pos + 4, 2 if _uint(data, pos, 1, stop) == 0 else 4, stop)
    items = _items(data, *children[b"iinf"])
    locations = _locations(data, *children[b"iloc"])
    if primary not in items or items[primary][0] not in _IMAGE_ITEMS or set(locations) - set(items):
        _refuse()
    described = _references(data, *children[b"iref"]) if b"iref" in children else {}
    mdat = [(p, e) for kind, _, p, e in top if kind == b"mdat"]
    return primary, items, locations, described, mdat, padding


def _spans(data, item_id, locations, mdat):
    """File ranges of a metadata item, which must sit inside 'mdat'."""
    method, extents = locations.get(item_id, (None, []))
    if method != 0 or not extents:
        _refuse()
    spans = [(offset, offset + length) for offset, length in extents]
    if any(not any(a >= start and b <= end for start, end in mdat) for a, b in spans):
        _refuse()
    return spans


def _orientation(payload):
    """EXIF Orientation from an Exif item (4-byte header offset, then TIFF)."""
    tiff = payload[4 + int.from_bytes(payload[:4], "big") :]
    if tiff[:4] not in (b"II*\0", b"MM\0*"):
        _refuse("This photo's EXIF block could not be read.")
    exif = Image.Exif()
    try:
        exif.load(tiff)
        value = exif.get(_ORIENTATION)
    except Exception:
        _refuse("This photo's EXIF block could not be read.")
    if value is not None and (type(value) is not int or value not in range(1, 9)):
        _refuse("Image orientation could not be verified.")
    return value


def _blank_exif(orientation, size):
    """An EXIF item holding nothing but the orientation, padded to size."""
    entries = b""
    if orientation is not None:
        entries = struct.pack(">HHIHH", _ORIENTATION, 3, 1, orientation, 0)
    block = b"\0\0\0\0MM\0*\0\0\0\x08" + struct.pack(">H", len(entries) // 12) + entries + bytes(4)
    if len(block) > size:
        _refuse()
    return block.ljust(size, b"\0")


def _is_technical_xmp(payload):
    """True when every name is in a gain map namespace and only Apple elements
    carry text. A document type, and so any entity, is rejected by the parser
    in whatever encoding it arrives."""
    parser = expat.ParserCreate(namespace_separator=" ")
    open_elements = []

    def refuse(*_):
        raise ValueError("not technical XMP")

    def check(name):
        if name.rpartition(" ")[0] not in _TECHNICAL_XMP:
            refuse()

    def start(name, attributes):
        for each in (name, *attributes):
            check(each)
        open_elements.append(name)

    def text(value):
        if value.strip() and not open_elements[-1].startswith("http://ns.apple.com/"):
            refuse()

    parser.StartDoctypeDeclHandler = refuse
    parser.CommentHandler = refuse
    parser.StartElementHandler = start
    parser.EndElementHandler = lambda _: open_elements.pop()
    parser.CharacterDataHandler = text
    try:
        parser.Parse(payload.rstrip(b"\0"), True)
    except (expat.ExpatError, ValueError, LookupError):
        return False
    return True


def _decode(data):
    try:
        from pillow_heif import open_heif
    except ImportError:
        _refuse("HEIC/HEIF export requires pillow-heif.")
    try:
        structure = _parse_heif_structure_stream(io.BytesIO(data), len(data))
        if structure is None or _heif_structure_issue(structure, len(data)):
            _refuse("Image did not pass a strict decode.")
        photo = open_heif(io.BytesIO(data), convert_hdr_to_8bit=False)
        if photo.size[0] * photo.size[1] > _MAX_PIXELS or len(photo) != 1:
            _refuse("Image is too large or has multiple pictures.")
        pixels = (photo.mode, photo.size, bytes(photo.data), photo.info.get("icc_profile"))
    except UnsupportedHeic:
        raise
    except Exception as exc:
        raise UnsupportedHeic("Image did not pass a strict decode.") from exc
    return pixels, structure["has_transform"]


def scrub_heic(data: bytes) -> bytes:
    """Return the scrubbed copy, verified by reading it back."""
    pixels, has_transform = _decode(data)
    primary, items, locations, described, mdat, padding = _parse(data)

    out = bytearray(data)
    metadata = {}  # item id -> file ranges
    for item_id, (item_type, _) in items.items():
        if item_type in (b"Exif", b"mime"):
            metadata[item_id] = _spans(data, item_id, locations, mdat)

    used = []  # ranges that other items need
    for item_id, (method, extents) in locations.items():
        if method == 0 and item_id not in metadata:
            used.extend((offset, offset + length) for offset, length in extents)
    for spans in metadata.values():
        if any(a < end and b > start for a, b in spans for start, end in used):
            _refuse()

    written = {}  # item id -> the exact bytes the copy must hold
    for item_id, spans in metadata.items():
        payload = b"".join(data[a:b] for a, b in spans)
        targets = described.get(item_id, set())
        if items[item_id][0] == b"Exif":
            orientation = _orientation(payload)
            blank = _blank_exif(orientation, len(payload))
        else:
            if not has_transform and set(_XMP_ORIENTATION.findall(payload)) - {b"1"}:
                _refuse("This photo's rotation is stored where it cannot be kept.")
            auxiliary = targets and primary not in targets
            if auxiliary and _is_technical_xmp(payload):
                blank = payload
            else:
                packet = _EMPTY_XMP if len(payload) >= len(_EMPTY_XMP) else b""
                blank = packet.ljust(len(payload), b" ")
        written[item_id] = blank
        offset = 0
        for a, b in spans:
            out[a:b] = blank[offset : offset + b - a]
            offset += b - a

    # Padding and leftover bytes can hold stale metadata; nothing refers to them.
    for a, b in padding:
        out[a:b] = bytes(b - a)
    kept = sorted(used + [span for spans in metadata.values() for span in spans])
    for start, end in mdat:
        pos = start
        for a, b in [*kept, (end, end)]:
            gap_end = min(max(a, pos), end)
            out[pos:gap_end] = bytes(gap_end - pos)
            pos = max(pos, min(b, end))

    copy = bytes(out)
    _verify(data, copy, pixels, metadata, written)
    return copy


def _verify(source, copy, pixels, metadata, written):
    """Read the copy back: same pictures, and none of the old metadata."""
    from pillow_heif import open_heif

    if len(copy) != len(source) or _decode(copy)[0] != pixels:
        _refuse("Scrubbing would change the displayed image.")
    _, _, locations, _, mdat, _ = _parse(copy)
    for item_id in metadata:
        spans = _spans(copy, item_id, locations, mdat)
        if b"".join(copy[a:b] for a, b in spans) != written[item_id]:
            _refuse("Scrubbed copy did not round-trip as intended.")
    info = open_heif(io.BytesIO(copy)).info
    exif = Image.Exif()
    if info.get("exif"):
        exif.load(info["exif"])
    if set(exif) - {_ORIENTATION}:
        _refuse("Scrubbed copy still contains metadata.")
    if info.get("xmp") and info["xmp"].strip(b" \0") not in (b"", _EMPTY_XMP):
        _refuse("Scrubbed copy still contains metadata.")
