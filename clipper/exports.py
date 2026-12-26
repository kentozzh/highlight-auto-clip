"""Readable names for published videos, derived from original upload metadata."""

import re
from pathlib import Path, PureWindowsPath

_EPISODE = (r"(?:第\s*[\d〇零一二两三四五六七八九十百千]+\s*[集话話回]"
            r"|(?:s\d+\s*)?e(?:p(?:isode)?)?[\s._-]*\d+)")
_SUFFIX = re.compile(rf"(?:(?<![a-z]){_EPISODE}|(?:^|[\s._-])\d+)[\s)）】\]]*$", re.IGNORECASE)
_PREFIX = re.compile(rf"^[\s(（【\[]*{_EPISODE}[\s._—–)）】\]-]+", re.IGNORECASE)


def drama_title(original_name: str) -> str:
    stem = Path(original_name.replace("\\", "/")).stem
    title = _SUFFIX.sub("", stem)
    if title == stem:
        title = _PREFIX.sub("", stem)
    title = title.rstrip(" ._-[（(【—–")
    title = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", title).strip(" .") or "未命名剧"
    if PureWindowsPath(title).is_reserved():
        title = "_" + title
    return title[:80].rstrip(" .")


def clip_filename(title: str, first_index: int, count: int, item: dict, rank: int,
                  variant: str, *, multiple: bool, dual: bool) -> str:
    """The editor uses one-based upload positions, independent of the submitted numbering."""
    def span(start, end):
        return str(start) if start == end else f"{start}-{end}"

    submitted = span(first_index, first_index + count - 1)
    used = span(first_index + item["first_episode"] - 1, first_index + item["last_episode"] - 1)
    suffix = "" if used == submitted else f"（提交第{submitted}集）"
    if multiple:
        suffix += f"（高光{rank}）"
    if variant == "prefixed":
        suffix += "（高光＋完整原片）"
    elif dual:
        suffix += "（独立高光）"
    return f"{title}第{used}集{suffix}.mp4"
