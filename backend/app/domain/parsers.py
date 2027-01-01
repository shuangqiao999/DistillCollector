"""题集解析器 — 设计书 §5.1/§5.5：流式、编码检测、坏行容错。

- csv：首行表头，csv.DictReader 流式（行号 = 物理行，表头为第 1 行）。
- txt：每行一条 prompt，空行标记 is_empty 由服务层计入 skipped。
- jsonl：逐行 json.loads；非法行标记 error（服务层计入 failed）。
- json：全量加载（数组或 {"data":[...]}），调用方先做大小校验。

非 dict 元素（txt 行 / json·jsonl 中的纯字符串）视为「仅 prompt」行。
"""
from __future__ import annotations

import codecs
import csv
import json
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import chardet

FORMATS = ("csv", "txt", "jsonl", "json")

# chardet 常见别名归一
_ENCODING_ALIASES = {
    "gb2312": "gbk",
    "gb_2312": "gbk",
    "ascii": "utf-8",
    "utf8": "utf-8",
    "windows-1252": "latin-1",
}


class ParseError(Exception):
    """致命解析错误（如 .json 结构非法），整批拒绝。"""


@dataclass
class ParsedRow:
    row_number: int  # 1-based 物理行号（csv 表头 = 1，数据自 2 起）
    data: dict | str | None  # csv/jsonl/json：dict；txt/纯字符串行：str
    error: str | None = None  # 坏行原因（invalid_json 等）
    raw: str = ""  # 原始行文本（错误报告用）
    is_empty: bool = False  # 空行（strip 后为空）


def detect_format(filename: str) -> str:
    ext = Path(filename).suffix.lower().lstrip(".")
    return ext if ext in FORMATS else ""


def detect_encoding(path: Path, sample_bytes: int = 65536) -> str:
    """编码检测（设计书 §5.4）：BOM → utf-8 自校验 → chardet 候选解码验证。

    chardet 对中文 GBK 文本置信度天然偏低（~0.1），不能作硬阈值；
    改用「能否成功解码」验证候选编码。utf-8 严格自同步，GBK 中文
    几乎不可能恰好是合法 utf-8，故先验证 utf-8。

    校验用增量解码器（final=False）：采样边界恰好截断多字节字符时，
    尾部不完整序列被缓冲而非报错——若用严格 decode，>64KB 的无 BOM
    UTF-8 中文文件有约 2/3 概率因边界截断而误判为 gb18030/latin-1，
    整文件乱码静默入库（审查第 2 轮 S1）。中部非法字节仍会正确抛错。
    """
    try:
        with open(path, "rb") as f:
            sample = f.read(sample_bytes)
    except OSError:
        return "utf-8"
    if not sample:
        return "utf-8"
    if sample.startswith(b"\xef\xbb\xbf"):
        return "utf-8-sig"
    # utf-8 自校验：增量解码容忍尾部截断，干净即采信
    try:
        codecs.getincrementaldecoder("utf-8")().decode(sample, final=False)
        return "utf-8"
    except UnicodeDecodeError:
        pass
    try:
        guess = chardet.detect(sample)
    except Exception:
        guess = None
    candidates: list[str] = []
    if guess:
        enc = (guess.get("encoding") or "").lower()
        enc = _ENCODING_ALIASES.get(enc, enc)
        if enc:
            candidates.append(enc)
    # 兜底候选（按常见度排序；latin-1 可解码任意字节，永远成功）
    candidates.extend(["gb18030", "gbk", "big5", "shift_jis", "euc-kr", "latin-1"])
    for enc in candidates:
        try:
            codecs.lookup(enc)
        except LookupError:
            continue
        try:
            # 同 utf-8 校验：候选编码也容忍采样尾部截断
            codecs.getincrementaldecoder(enc)().decode(sample, final=False)
            return enc
        except (LookupError, UnicodeDecodeError):
            continue
    return "utf-8"  # 理论上不可达（latin-1 兜底）；到达时由 errors="replace" 容错


def _open_text(path: Path, encoding: str):
    # errors="replace"：坏字节不中断大文件解析（设计书 §5.5 容错）
    return open(path, "r", encoding=encoding, errors="replace", newline="")  # noqa: SIM117


def _iter_csv(path: Path, encoding: str) -> Iterator[ParsedRow]:
    with _open_text(path, encoding) as f:
        reader = csv.DictReader(f)
        for row in reader:
            # 审查第 2 轮 L2：用 reader.line_num（物理行号）而非逻辑记录计数
            # ——含跨行引号字段时两者偏移，错误报告按物理行定位才不误导。
            # 行号 = 记录结束的物理行（单行记录与表头偏移语义不变）。
            i = reader.line_num
            data = {k: ("" if v is None else v) for k, v in row.items() if k}
            raw = ",".join(str(v) for v in data.values())
            yield ParsedRow(row_number=i, data=data, raw=raw)


def _iter_txt(path: Path, encoding: str) -> Iterator[ParsedRow]:
    with _open_text(path, encoding) as f:
        for i, line in enumerate(f, start=1):
            raw = line.rstrip("\r\n")
            yield ParsedRow(
                row_number=i,
                data=raw,
                raw=raw,
                is_empty=not raw.strip(),
            )


def _iter_jsonl(path: Path, encoding: str) -> Iterator[ParsedRow]:
    with _open_text(path, encoding) as f:
        for i, line in enumerate(f, start=1):
            raw = line.rstrip("\r\n")
            if not raw.strip():
                yield ParsedRow(row_number=i, data=None, raw=raw, is_empty=True)
                continue
            try:
                obj = json.loads(raw)
            except json.JSONDecodeError:
                yield ParsedRow(row_number=i, data=None, error="invalid_json", raw=raw)
                continue
            if isinstance(obj, dict):
                yield ParsedRow(row_number=i, data=obj, raw=raw)
            elif isinstance(obj, str):
                # 纯字符串行：视为仅 prompt（设计书审查 §2.5 决策）
                yield ParsedRow(row_number=i, data=obj, raw=raw)
            else:
                yield ParsedRow(
                    row_number=i, data=None, error="not_object", raw=raw
                )


def _iter_json(path: Path, encoding: str) -> Iterator[ParsedRow]:
    try:
        with _open_text(path, encoding) as f:
            text = f.read()
    except OSError as e:
        raise ParseError(f"文件读取失败: {e}") from e
    try:
        obj = json.loads(text)
    except json.JSONDecodeError as e:
        raise ParseError(f"JSON 解析失败: {e}") from e
    if isinstance(obj, dict) and isinstance(obj.get("data"), list):
        items = obj["data"]
    elif isinstance(obj, list):
        items = obj
    else:
        raise ParseError('JSON 须为数组或 {"data": [...]} 结构')
    for idx, item in enumerate(items, start=1):
        raw = json.dumps(item, ensure_ascii=False)
        if isinstance(item, dict):
            yield ParsedRow(row_number=idx, data=item, raw=raw)
        elif isinstance(item, str):
            yield ParsedRow(row_number=idx, data=item, raw=raw)
        else:
            yield ParsedRow(row_number=idx, data=None, error="not_object", raw=raw)


def iter_rows(path: Path, fmt: str, encoding: str) -> Iterator[ParsedRow]:
    """按格式流式逐行 yield；调用方负责行数上限与事务节奏。"""
    if fmt == "csv":
        yield from _iter_csv(path, encoding)
    elif fmt == "txt":
        yield from _iter_txt(path, encoding)
    elif fmt == "jsonl":
        yield from _iter_jsonl(path, encoding)
    elif fmt == "json":
        yield from _iter_json(path, encoding)
    else:
        raise ParseError(f"不支持的格式: {fmt}")


def detect_columns(path: Path, fmt: str, encoding: str, max_rows: int = 200) -> list[str]:
    """列探测（csv 表头 / json·jsonl 前 max_rows 个 dict 行的键并集）。"""
    if fmt == "csv":
        try:
            with _open_text(path, encoding) as f:
                reader = csv.reader(f)
                header = next(reader, None)
            return [h.strip() for h in (header or []) if h and h.strip()]
        except (OSError, StopIteration):
            return []
    columns: list[str] = []
    seen = 0
    try:
        for row in iter_rows(path, fmt, encoding):
            if row.is_empty or row.error or not isinstance(row.data, dict):
                continue
            seen += 1
            for k in row.data.keys():
                if k not in columns:
                    columns.append(str(k))
            if seen >= max_rows:
                break
    except (ParseError, OSError):
        pass
    return columns