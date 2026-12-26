"""Three-column workbooks for ordered series imports."""

from dataclasses import dataclass
from io import BytesIO
from itertools import pairwise
from typing import BinaryIO
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile, ZipFile
from zlib import error as ZlibError

from .download import MAX_SERIES_EPISODES, DownloadError, parse_url


HEADERS = ("短剧名", "短剧集号", "video_url")
MAX_SHEET_BYTES = 5 * 1024 * 1024


class SheetError(ValueError):
    pass


@dataclass(frozen=True)
class Series:
    title: str
    first_index: int
    urls: list[str]

    def summary(self):
        return {"title": self.title, "first_index": self.first_index, "count": len(self.urls)}


def template() -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    from openpyxl.worksheet.datavalidation import DataValidation

    book = Workbook()
    sheet = book.active
    sheet.title = "视频导入"
    sheet.append(HEADERS)
    for cell, width in zip(sheet[1], (32, 16, 80)):
        sheet.column_dimensions[cell.column_letter].width = width
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="23483D")
    sheet.freeze_panes = "A2"
    check = DataValidation(type="whole", operator="greaterThanOrEqual", formula1="0", showErrorMessage=True)
    sheet.add_data_validation(check)
    check.add("B2:B10001")
    output = BytesIO()
    book.save(output)
    return output.getvalue()


def _episode_index(value, row: int) -> int:
    if isinstance(value, str) and value.strip().isdecimal() and len(value.strip()) <= 16:
        value = int(value.strip())
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if type(value) is not int or not 0 <= value < 2**53:
        raise SheetError(f"第 {row} 行的短剧集号须为非负整数。")
    return value


def _group_rows(sheet) -> list[Series]:
    # Ignore inaccurate dimensions written by some spreadsheet exporters.
    sheet.reset_dimensions()
    rows = sheet.iter_rows(values_only=True)
    header = next(rows, ())
    if tuple(header[:3]) != HEADERS or any(v is not None for v in header[3:]):
        raise SheetError("首行须依次为 短剧名、短剧集号、video_url，且仅限三列。")
    groups: dict[str, dict[int, str]] = {}
    for number, row in enumerate(rows, 2):
        if number > 10001:
            raise SheetError("工作表最多支持 10000 行数据。")
        if not any(v is not None for v in row):
            continue
        if len(row) < 3 or any(v is not None for v in row[3:]):
            raise SheetError(f"第 {number} 行须填写且仅填写三列。")
        title, index, url = row[:3]
        if not isinstance(title, str) or not title.strip() or title.startswith("="):
            raise SheetError(f"第 {number} 行须填写短剧名。")
        title = title.strip()
        if len(title) > 200 or not title.isprintable():
            raise SheetError(f"第 {number} 行短剧名过长或包含无效字符。")
        index = _episode_index(index, number)
        episodes = groups.setdefault(title, {})
        if index in episodes:
            raise SheetError(f"第 {number} 行「{title}」第 {index} 集重复。")
        try:
            address = parse_url(url.strip() if isinstance(url, str) else "", index)
        except DownloadError:
            raise SheetError(f"第 {number} 行的 video_url 须为 HTTP 或 HTTPS 直链。") from None
        if str(address) in episodes.values():
            raise SheetError(f"第 {number} 行的 video_url 与同剧其他集重复。")
        episodes[index] = str(address)
        if len(episodes) > MAX_SERIES_EPISODES:
            raise SheetError(f"「{title}」超过 {MAX_SERIES_EPISODES} 集。")
    if not groups:
        raise SheetError("请在表头下方填写分集数据。")
    result = []
    for title, episodes in groups.items():
        indices = sorted(episodes)
        for previous, current in pairwise(indices):
            if current != previous + 1:
                raise SheetError(f"「{title}」缺少第 {previous + 1} 集，请补齐连续集号。")
        result.append(Series(title, indices[0], [episodes[i] for i in indices]))
    return result


def read_series(stream: BinaryIO) -> list[Series]:
    from openpyxl import load_workbook
    from openpyxl.utils.exceptions import InvalidFileException

    try:
        with ZipFile(stream) as archive:
            if sum(entry.file_size for entry in archive.infolist()) > 32 * 1024 * 1024:
                raise SheetError("工作簿解压后过大，请拆分表格。")
        book = load_workbook(stream, read_only=True, keep_links=False)
        try:
            return _group_rows(book.worksheets[0])
        finally:
            book.close()
    except SheetError:
        raise
    except (
        BadZipFile,
        ZlibError,
        ParseError,
        InvalidFileException,
        OSError,
        RuntimeError,
        ValueError,
        TypeError,
        LookupError,
        AttributeError,
        OverflowError,
        EOFError,
    ):
        # Invalid ZIP/XML/workbook errors may contain sensitive cell contents.
        raise SheetError("无法读取 XLSX，请按模板填写并保存为未加密的 .xlsx 文件。") from None
