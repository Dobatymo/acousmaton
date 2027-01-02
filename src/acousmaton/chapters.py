"""ID3v2.3 chapter frames in playback order, even for readers that ignore the TOC.

https://id3.org/id3v2-chapters-1.0
"""

from hashlib import sha256
from struct import pack

from .youtube import Episode

UNKNOWN = 0xFFFFFFFF


def chapter_version(tag: bytes) -> str:
    """Identify the exact ID3 prefix that offsets every MP3 byte range."""
    return sha256(tag).hexdigest()[:16]


def _frame(name: bytes, data: bytes) -> bytes:
    # ID3v2.3 frame lengths are ordinary big-endian integers. Both flags are zero.
    return pack(">4sIxx", name, len(data)) + data


def _title(text: str) -> bytes:
    return _frame(b"TIT2", b"\x01\xff\xfe" + text.encode("utf-16-le") + b"\0\0")


def _end(episode: Episode) -> int:
    return min(episode.duration * 1000, UNKNOWN) if episode.duration else UNKNOWN


def chapter_markers(episode: Episode) -> list[tuple[int, str]]:
    """Use one millisecond timeline for JSON and ID3. Keep the source markers intact."""
    end = _end(episode)
    chapters = []
    for marker in episode.chapters or ():
        if not 0 <= marker["startTime"] < end / 1000:
            continue
        start = round(marker["startTime"] * 1000)
        title = marker["title"].replace("\0", "").replace("\n", " ").replace("\r", " ")
        if title.strip() and start < end and (not chapters or start > chapters[-1][0]):
            chapters.append((start, title))
    return chapters


def chapter_tag(episode: Episode, chapters: list[tuple[int, str]] | None = None) -> bytes:
    if chapters is None:
        chapters = chapter_markers(episode)
    if not chapters:
        return b""

    end = _end(episode)
    ids = [f"ch{i:03}\0".encode("ascii") for i in range(len(chapters))]
    frames = []
    # Top-level and ordered. The entry count is one byte. Longer lists can
    # still be represented in full as standalone CHAP frames.
    if len(ids) <= 255:
        toc = b"toc\0\x03" + bytes([len(ids)]) + b"".join(ids) + _title("Chapters")
        frames.append(_frame(b"CTOC", toc))
    for i, (start, title) in enumerate(chapters):
        stop = chapters[i + 1][0] if i + 1 < len(chapters) else end
        # Use millisecond timestamps and leave both optional byte offsets unset.
        timing = pack(">IIII", start, stop, UNKNOWN, UNKNOWN)
        frames.append(_frame(b"CHAP", ids[i] + timing + _title(title)))

    data = b"".join(frames)
    # Only the outer tag size uses seven bits per byte.
    size = bytes((len(data) >> shift) & 0x7F for shift in (21, 14, 7, 0))
    return b"ID3\x03\0\0" + size + data
