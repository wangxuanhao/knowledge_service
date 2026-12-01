"""Read the supplied ledgers and reconcile them with the extracted originals."""
import csv
import hashlib
import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path, PureWindowsPath
from urllib.parse import unquote, urlsplit, urlunsplit

from openpyxl import load_workbook

ECON = "平台经济规则"
APP = "平台APP规则"
REG = "监管依据清单"
LIBRARIES = (REG, ECON, APP)
PLACEHOLDERS = {"无", "未提供", "不详", "暂无", "未知", "—", "-", "/", "#######"}
UNAVAILABLE = {"内容不存在", "无权限查看", "采集失败", "链接无文字", "截图为空",
               "链接内容不符", "抓取失败", "正文为空", "未找到正文"}
PLATFORMS = {
    "京东": "jd", "美团": "meituan", "美团2": "meituan-center", "淘宝": "taobao",
    "淘宝闪购": "taobao-flash", "天猫": "tmall", "小红书": "xiaohongshu",
    "拼多多": "pinduoduo", "快手": "kuaishou", "抖音": "douyin",
    "抖音电商": "douyin-commerce", "抖音生活服务": "douyin-local",
}
MARKDOWN_TITLE = re.compile(r"^\s{0,3}#\s+(.+?)\s*#*\s*$")
HEAD_FIELD = re.compile(
    r"^\s*(?:\*\*)?(清单文件名称|发布单位|发布时间|发布日期|更新日期|更新时间|"
    r"生效日期|生效时间|是否生效|是否为空|效力层级|采集状态|提取状态|"
    r"版本|规则链接|原文链接|来源链接|来源)(?:\*\*)?\s*[:：]\s*(.+?)\s*$")
NUMBER = re.compile(r"^[0-9A-Za-z-]+$")
URL_RE = re.compile(r"https?://[^\s<>\])]+", re.I)


def digest(value):
    return hashlib.sha256(value if isinstance(value, bytes) else value.encode("utf-8")).hexdigest()


def identity(prefix, *parts):
    return f"{prefix}-{digest(chr(31).join(parts))[:32]}"


def scalar(value):
    if isinstance(value, datetime):
        return value.isoformat(sep=" ")
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return "" if value is None else str(value).strip()


def known(value):
    return value if value and value not in PLACEHOLDERS else ""


def title_key(text):
    text = unicodedata.normalize("NFKC", text).replace(r"\_", "_").replace("**", "")
    text = re.sub(r"\s+", "", text)
    return text.strip("《》") if text.startswith("《") and text.count("《") == 1 and text.endswith("》") else text


def source_url(value):
    match = URL_RE.search(value)
    if not match:
        return ""
    extracted = match.group().rstrip("。；，、")
    # Spaces in authoritative download URLs may be literal in a ledger cell.
    if value.startswith(extracted) and not re.search(r"[\]<>]", value):
        extracted = value.strip()
    try:
        parsed = urlsplit(extracted)
        if not parsed.hostname:
            return ""
        # The hash fragment is part of several rule-center routes.
        return urlunsplit((parsed.scheme.lower(), parsed.netloc.lower(), unquote(parsed.path),
                           parsed.query, parsed.fragment))
    except ValueError:
        return ""


def date_value(value):
    matched = re.fullmatch(r"(\d{4})[-/年.](\d{1,2})[-/月.](\d{1,2})(?:日| 00:00:00)?",
                           value)
    if matched:
        try:
            return date(*map(int, matched.groups())).isoformat()
        except ValueError:
            return None
    return None


def read_text(data):
    encodings = ("utf-16",) if data.startswith((b"\xff\xfe", b"\xfe\xff")) else ("utf-8-sig", "gb18030")
    for encoding in encodings:
        try:
            return data.decode(encoding), encoding
        except UnicodeError:
            continue
    raise UnicodeError("正文编码无法识别")


def parse_text(text, fallback):
    """Return the display title, explicit header fields and zero-based body start."""
    lines = text.splitlines()
    index = 0
    while index < len(lines) and not lines[index].strip():
        index += 1
    title = fallback
    if index < len(lines):
        matched = MARKDOWN_TITLE.match(lines[index])
        if matched:
            title = matched[1].strip()
            index += 1
    fields = {}
    while index < min(len(lines), 50):
        line = lines[index].strip()
        matched = HEAD_FIELD.match(line)
        if matched:
            fields[matched[1]] = matched[2]
        elif line:
            break
        index += 1
    return title, fields, index


@dataclass(frozen=True)
class Row:
    path: str
    sheet: str
    number: int
    values: dict

    def get(self, *names):
        return next((self.values[name] for name in names if self.values.get(name)), "")

    @property
    def title(self):
        return self.get("规则名称", "名称", "文件名称")

    @property
    def url(self):
        return self.get("规则链接", "正文链接") or (
            self.get("截图") if self.get("截图").startswith(("https://", "http://")) else "")

    @property
    def unavailable(self):
        # 已失效仍保留正文。是否为空=否是清单覆盖标记。
        return any(value in UNAVAILABLE for value in
                   (self.get("是否为空"), self.get("采集状态"), self.get("识别状态"),
                    self.get("是否生效"))) or self.get("是否为空") == "是"


@dataclass
class Document:
    library: str
    shard: str
    platform: str
    key: str
    title: str
    number: str = ""
    rows: list = field(default_factory=list)
    files: list = field(default_factory=list)

    @property
    def identifier(self):
        return identity("doc", self.library, self.shard, self.key)


def xlsx_rows(root, path):
    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        for sheet in workbook:
            values = sheet.values
            headers = [scalar(value) for value in next(values)]
            for index, row in enumerate(values, 2):
                fields = {key: scalar(value) for key, value in zip(headers, row)
                          if key and value is not None and scalar(value)}
                if fields:
                    yield Row(path.relative_to(root).as_posix(), sheet.title, index, fields)
    finally:
        workbook.close()


def csv_rows(root, path):
    text, _ = read_text(path.read_bytes())
    for index, row in enumerate(csv.DictReader(text.splitlines(keepends=True)), 2):
        fields = {key: scalar(value) for key, value in row.items()
                  if key and value is not None and scalar(value)}
        if fields:
            yield Row(path.relative_to(root).as_posix(), "", index, fields)


def collect_ledgers(root, issue, counts):
    groups = defaultdict(dict)

    def add(library, shard, platform, key, row, number):
        document = groups[library, shard].setdefault(
            key, Document(library, shard, platform, key, row.title, number))
        document.rows.append(row)
        counts[f"台账行/{library}/{shard}"] += 1
        counts[f"使用清单/{row.path}"] += 1
        return document

    econ = root / ECON
    ledgers = sorted(econ.glob("平台经济规则抓取台账*.xlsx"))
    available_ledgers = []
    fingerprints = {}
    for path in sorted(ledgers, reverse=True):
        fingerprint = digest(path.read_bytes())
        if fingerprint in fingerprints:
            issue("相同台账副本", path.relative_to(root).as_posix(), fingerprints[fingerprint])
        else:
            fingerprints[fingerprint] = path.relative_to(root).as_posix()
            available_ledgers.append(path)
    if not available_ledgers:
        raise FileNotFoundError(econ / "平台经济规则抓取台账*.xlsx")

    def add_econ(row, platform):
        number = row.get("规则ID")
        # 京东移动和京东桌面清单使用相同编号空间。日期差异保存在各自的证据节点。
        key = f"id:{number}:{title_key(row.title)}" if number else source_url(row.url)
        key = key or f"row:{row.path}:{row.number}"
        add(ECON, platform, platform, key, row, number)

    for ledger in available_ledgers:
        for row in xlsx_rows(root, ledger):
            add_econ(row, row.sheet)
    for platform in ("抖音电商", "快手"):
        for row in csv_rows(root, econ / platform / "采集台账.csv"):
            add_econ(row, platform)
    meituan = econ / "美团" / "采集明细.csv"
    for row in csv_rows(root, meituan):
        add_econ(row, "美团")

    for row in xlsx_rows(root, root / APP / "平台APP规则台账.xlsx"):
        if row.sheet == "美团APP2":
            url = source_url(row.url)
            number = row.get("规则ID")
            key = f"url:{url}:{title_key(row.title)}" if url else f"id:{number}:{title_key(row.title)}"
            add(APP, "美团2", "美团", key, row, number)
            continue
        platform = row.sheet.removesuffix("APP")
        raw_path = row.get("结果文件", "TXT文件")
        if not raw_path and (row.get("是否为空") == "是" or not row.title):
            issue("APP空导航记录", f"{row.path}#{row.sheet}!{row.number}", row.get("步骤", "识别状态"))
            counts["APP空导航行"] += 1
            counts[f"台账行/{APP}/{platform}"] += 1
            counts[f"使用清单/{row.path}"] += 1
            continue
        number = row.get("原表行号") or str(row.number)
        key = f"app:{number}"
        add(APP, platform, platform, key, row, number)

    ledger = root / REG / "平台经济领域监管依据文件抓取台账.xlsx"
    for row in xlsx_rows(root, ledger):
        number = row.get("序号")
        if not number.isdecimal():
            raise ValueError(f"监管清单序号无效：{row.path}#{row.number}")
        add(REG, REG, "", f"id:{int(number)}", row, number)
    return groups


def candidate_file_names(stem):
    parts = stem.split("_")
    for tail in (1, 2):
        if len(parts) > tail and NUMBER.fullmatch(parts[-tail]):
            if tail == 2 and not parts[-1].isdecimal():
                continue
            heading = "_".join(parts[:-tail])
            yield parts[-tail], heading.partition("_")[2] or heading


def match_files(root, library, shard, documents, issue, counts):
    by_id = defaultdict(list)
    by_url = defaultdict(list)
    by_path = defaultdict(list)
    for document in documents.values():
        if document.number:
            by_id[document.number].append(document)
        for row in document.rows:
            if url := source_url(row.url):
                by_url[url].append(document)
            if raw_path := row.get("结果文件", "TXT文件", "正文文件"):
                by_path[PureWindowsPath(raw_path).name].append(document)
    directory = root / library if library == REG else root / library / shard
    for path in sorted(directory.iterdir()):
        if not path.is_file() or path.suffix.lower() not in {".md", ".txt"}:
            continue
        relative = path.relative_to(root).as_posix()
        counts[f"候选正文/{library}/{shard}"] += 1
        if path.stem == "使用说明":
            issue("采集说明文件", relative, "")
            continue
        try:
            with path.open("rb") as handle:
                head, _ = read_text(handle.read(24576) if path.stat().st_size <= 24576
                                    else handle.read(24576).rsplit(b"\n", 1)[0])
        except UnicodeError:
            try:
                head, _ = read_text(path.read_bytes())
            except UnicodeError:
                issue("无法解码正文", relative, "")
                continue
        title, fields, _ = parse_text(head, "")
        candidates = list(by_path.get(path.name, ()))
        number = ""
        if library == REG:
            number = str(int(path.stem.partition("_")[0]))
            candidates = list(by_id.get(number, ()))
        elif library == APP and shard == "美团2":
            number = path.stem.partition("_")[0]
            url = source_url(fields.get("来源", ""))
            candidates = list(by_url.get(url, ())) if url else []
            candidates = [item for item in candidates if title_key(title) == title_key(item.title)]
        elif library == ECON and not candidates:
            parsed = list(candidate_file_names(path.stem))
            number = parsed[0][0] if parsed else ""
            url = source_url(fields.get("来源", "") or fields.get("规则链接", ""))
            direct = list(by_url.get(url, ())) if url else []
            for parsed_number, filename_title in parsed:
                same_id = by_id.get(parsed_number, ())
                keys = {title_key(title), title_key(filename_title)} - {""}
                exact = [item for item in same_id if title_key(item.title) in keys]
                if exact:
                    candidates, number = exact, parsed_number
                    break
            if direct:
                exact = [item for item in direct if title_key(item.title) == title_key(title)]
                candidates = exact or candidates
            if not candidates and number and len(by_id.get(number, ())) == 1:
                candidate = by_id[number][0]
                # Some platforms remove punctuation in filenames. Keep the mismatch explicit.
                headers = [fields.get("清单文件名称", ""), title]
                if not any(headers):
                    candidates = [candidate]
        elif library == APP and not candidates:
            number = path.stem.partition("_")[0].lstrip("0")
        unique = {item.identifier: item for item in candidates}
        if len(unique) == 1:
            document = next(iter(unique.values()))
            counts[f"匹配台账正文/{library}/{shard}"] += 1
        else:
            issue("正文匹配有歧义" if unique else "正文无可靠台账匹配",
                  relative, ", ".join(sorted(unique)))
            key = f"file:{path.name}"
            platform = "美团" if shard == "美团2" else shard
            document = documents.setdefault(
                key, Document(library, shard, platform if library != REG else "",
                              key, title or path.stem, number))
        document.files.append((path, relative))


def load_sources(root, issue, counts):
    groups = collect_ledgers(root, issue, counts)
    for library in (ECON, APP):
        for directory in sorted((root / library).iterdir()):
            if directory.is_dir() and directory.name in PLATFORMS:
                groups.setdefault((library, directory.name), {})
    for (library, shard), documents in sorted(groups.items()):
        match_files(root, library, shard, documents, issue, counts)
    return groups
