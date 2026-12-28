"""Integrity check for other Pillow-readable formats (TIFF, WebP, BMP, GIF)."""

import os

# ─── Generic PIL checker (TIFF, WebP, BMP, GIF) ───────────────────────────────


def check_generic_pillow(filepath: str):
    try:
        file_size = os.path.getsize(filepath)
        with open(filepath, "rb") as f:
            return check_generic_pillow_stream(f, file_size)
    except PermissionError:
        return "error", "Permission denied reading file"
    except Exception as e:
        err_lower = str(e).lower()
        if "truncated" in err_lower or "incomplete" in err_lower:
            return "partial", f"Image data truncated: {e!s}"
        return "corrupt", f"Decode error: {e!s}"


def check_generic_pillow_stream(f, file_size: int):
    """Stream form: reads only from the already-open checked file."""
    try:
        if file_size == 0:
            return "empty", "File is empty (0 bytes)"
        from PIL import Image

        f.seek(0)
        img = Image.open(f)
        # Every frame: a cut multi-page TIFF or GIF can still have a good first one
        for frame in range(getattr(img, "n_frames", 1)):
            img.seek(frame)
            img.load()
        return "ok", None

    except PermissionError:
        return "error", "Permission denied reading file"
    except Exception as e:
        err_lower = str(e).lower()
        if "truncated" in err_lower or "incomplete" in err_lower:
            return "partial", f"Image data truncated: {e!s}"
        return "corrupt", f"Decode error: {e!s}"
