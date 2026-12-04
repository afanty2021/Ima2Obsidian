"""IMA IndexedDB blob 解码层（纯函数、无 I/O）。

IMA（ima.copilot，内嵌 Chromium）把每个知识库的条目列表缓存为 IndexedDB
blob 文件，格式（2026-12-04 spike 实测）：

    [0:3]   Blink IndexedDB 外层压缩头：0xFF 0x11 0x02
    [3:]    Snappy 压缩块；解压后为
            0xFF 0x15 0xFE <8B 全零> 0xFF 0x10 <V8 ValueSerializer 字节流>

反序列化得到的结构（真实 blob 根是一层缓存信封）：
    {
      "value": {
        "folderIds": ["<kbId>", "folder_x", ...],
        "folders": {
          "<kbId>": {                   # 根目录：key == folder.knowledgeBaseId
            "list": [item, ...],        # 最新 50 条
            "isEnd": bool,              # False = 列表未取完（还有更早条目）
            "knowledgeBaseId": "<kbId>",
            "basicInfo": {"name": "<知识库名>", ...},
            ...
          },
          "folder_x": {...},            # 用户访问过的子文件夹（同构；
        },                              #   其 knowledgeBaseId 也等于根 kbId）
      },
      "expiresAt": None
    }

条目 item 关键字段：mediaType==6 为公众号文章；sourcePath 为原始微信 URL；
title 无 UI 截断；introduction 以「发布时间: YYYY年MM月DD日 HH:MM」开头。

零第三方依赖：Snappy 与 V8 ValueSerializer 均以标准库实现，兼容 Python 3.9。
任何格式偏差一律抛 IDBFormatError——调用方据此回落 AX 提取，绝不产出
半截/错位数据入库。
"""
import re
import struct
from datetime import date, datetime
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

# Blink IndexedDB blob 外层压缩头（实测固定 3 字节）
_BLOB_MAGIC = b"\xff\x11\x02"
# V8 ValueSerializer 版本信封：0xFF <varint version>，实测 version=0x10/0x0F
_V8_ENVELOPE_MIN = 0x0F
_V8_ENVELOPE_MAX = 0x11
# 公众号文章的 mediaType
_WECHAT_ARTICLE_MEDIA_TYPE = 6
_WECHAT_HOST = "mp.weixin.qq.com"

_PUBLISH_DATE_RE = re.compile(r"发布时间[:：]\s*(\d{4})年(\d{1,2})月(\d{1,2})日")
# 微信对近期文章显示省略年份的相对时间（实测 2026-12：234 条里 6 条）：
# 「发布时间: 8月18日 18:07」。年份由条目 createTime（入库时间）锚定——出版
# 必不晚于入库，故 (月,日) 晚于入库日则取上一年。实测 218 条带年份条目
# 用此规则推断 218/218 与文案明示年份一致。
_PUBLISH_DATE_NO_YEAR_RE = re.compile(r"发布时间[:：]\s*(\d{1,2})月(\d{1,2})日")


class IDBFormatError(ValueError):
    """IndexedDB blob 格式与预期不符（损坏 / 半写入 / IMA 升级改格式）。"""


# ==================== Snappy ====================

def _read_varint(src: bytes, pos: int) -> tuple:
    """读 LEB128 varint，返回 (值, 新位置)。越界抛 IDBFormatError。"""
    result = 0
    shift = 0
    n = len(src)
    while True:
        if pos >= n:
            raise IDBFormatError("snappy varint 越界")
        b = src[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if not (b & 0x80):
            return result, pos
        shift += 7
        if shift > 63:
            raise IDBFormatError("snappy varint 过长")


def snappy_decompress(src: bytes) -> bytes:
    """Snappy 块解压（纯标准库）。

    块格式：varint(原文长度) + 一串 tag。
      - literal：低 2 位 00，长度存高 6 位（<60 直接存 len-1；60..63 表示后随
        1~4 字节小端长度，存 len-1）
      - copy：低 2 位 01/10/11 分别为 1/2/4 字节偏移；长度分别为
        ((tag>>2)&7)+4、(tag>>2)+1、(tag>>2)+1
    损坏/截断/偏移越界一律抛 IDBFormatError（ValueError 子类）。
    """
    if not src:
        raise IDBFormatError("snappy 空输入")
    ulen, pos = _read_varint(src, 0)
    out = bytearray()
    n = len(src)
    while pos < n:
        tag = src[pos]
        pos += 1
        kind = tag & 0x03
        if kind == 0:
            ln_code = tag >> 2
            if ln_code < 60:
                length = ln_code + 1
            else:
                nb = ln_code - 59
                if pos + nb > n:
                    raise IDBFormatError("snappy literal 长度字段截断")
                length = int.from_bytes(src[pos:pos + nb], "little") + 1
                pos += nb
            if pos + length > n:
                raise IDBFormatError("snappy literal 数据截断")
            out.extend(src[pos:pos + length])
            pos += length
        else:
            if kind == 1:
                length = ((tag >> 2) & 0x07) + 4
                if pos >= n:
                    raise IDBFormatError("snappy copy1 偏移截断")
                offset = ((tag & 0xE0) << 3) | src[pos]
                pos += 1
            elif kind == 2:
                length = (tag >> 2) + 1
                if pos + 2 > n:
                    raise IDBFormatError("snappy copy2 偏移截断")
                offset = int.from_bytes(src[pos:pos + 2], "little")
                pos += 2
            else:
                length = (tag >> 2) + 1
                if pos + 4 > n:
                    raise IDBFormatError("snappy copy4 偏移截断")
                offset = int.from_bytes(src[pos:pos + 4], "little")
                pos += 4
            if offset == 0 or offset > len(out):
                raise IDBFormatError(f"snappy copy 偏移非法 offset={offset}")
            # 逐字节复制：copy 源与目标可重叠（RLE 式回引），不能切片
            start = len(out) - offset
            for i in range(length):
                out.append(out[start + i])
    # 原文长度校验：半写入/截断的 blob 表现为「解压提前结束、字节偏少」，
    # 是比逐 bit 校验更贴近真实故障形态的拦截点
    if len(out) != ulen:
        raise IDBFormatError(
            f"snappy 解压长度不符: 声明 {ulen} 实得 {len(out)}")
    return bytes(out)


# ==================== V8 ValueSerializer ====================

class _V8Deserializer:
    """V8 ValueSerializer 反序列化器（覆盖 IMA 缓存用到的 tag 子集）。

    tag 对照（v8/src/objects/value-serializer.cc）：
      '"' OneByteString(latin1)   'c' TwoByteString(UTF-16LE)
      'I' Int32(zigzag varint)    'U' Uint32(varint)   'N' Double(8B LE)
      'T' true  'F' false  '0' null  '_' undefined  '-' 数组空洞
      '^' ObjectReference(varint) 'o'/'{' JSObject   'A'/'$' 稠密数组
      'a'/'@' 稀疏数组  'D' Date(double ms)
      0xFF <varint> 版本信封  0x00 填充
    """

    def __init__(self, data: bytes):
        self.data = data
        self.pos = 0
        self.n = len(data)
        self.refs: List[Any] = []

    def _varint(self) -> int:
        val, self.pos = _read_varint(self.data, self.pos)
        return val

    def _zigzag(self) -> int:
        u = self._varint()
        return (u >> 1) ^ -(u & 1)

    def _take(self, count: int) -> bytes:
        if self.pos + count > self.n:
            raise IDBFormatError("v8 数据截断")
        chunk = self.data[self.pos:self.pos + count]
        self.pos += count
        return chunk

    def read_value(self) -> Any:
        # 跳过版本信封（0xFF + varint）与 0x00 填充
        while self.pos < self.n:
            tag = self.data[self.pos]
            if tag == 0xFF:
                self.pos += 1
                version = self._varint()
                if not (_V8_ENVELOPE_MIN <= version <= _V8_ENVELOPE_MAX):
                    raise IDBFormatError(f"v8 信封版本非预期: {version}")
                continue
            if tag == 0x00:
                self.pos += 1
                continue
            break
        if self.pos >= self.n:
            raise IDBFormatError("v8 流意外结束")
        tag = self.data[self.pos]
        self.pos += 1
        ch = chr(tag)
        if ch == '"':
            length = self._varint()
            return self._take(length).decode("latin1")
        if ch == "c":
            length = self._varint()
            raw = self._take(length)
            if length % 2:
                raise IDBFormatError("v8 TwoByteString 长度为奇数")
            return raw.decode("utf-16le")
        if ch == "I":
            return self._zigzag()
        if ch == "U":
            return self._varint()
        if ch == "N":
            return struct.unpack("<d", self._take(8))[0]
        if ch == "T":
            return True
        if ch == "F":
            return False
        if ch == "0":
            return None
        if ch == "_":
            return None   # undefined → None（与 null 同；缓存里不区分）
        if ch == "^":
            idx = self._varint()
            if idx >= len(self.refs):
                raise IDBFormatError("v8 ObjectReference 越界")
            return self.refs[idx]
        if ch == "o":
            obj: Dict[str, Any] = {}
            self.refs.append(obj)
            while self.pos < self.n and self.data[self.pos] != ord("{"):
                key = self.read_value()
                if not isinstance(key, str):
                    raise IDBFormatError("v8 JSObject 键非字符串")
                obj[key] = self.read_value()
            if self.pos >= self.n:
                raise IDBFormatError("v8 JSObject 未闭合")
            self.pos += 1   # consume '{'
            self._varint()  # 属性数（忽略）
            return obj
        if ch == "A":
            length = self._varint()
            arr: List[Any] = []
            self.refs.append(arr)
            for _ in range(length):
                arr.append(self.read_value())
            if self.pos >= self.n or self.data[self.pos] != ord("$"):
                raise IDBFormatError("v8 稠密数组未闭合")
            self.pos += 1   # consume '$'
            self._varint()  # 属性数
            self._varint()  # 元素数
            return arr
        if ch == "a":
            length = self._varint()
            sparse: Dict[int, Any] = {}
            self.refs.append(sparse)
            while self.pos < self.n and self.data[self.pos] != ord("@"):
                key = self.read_value()
                if not isinstance(key, int):
                    raise IDBFormatError("v8 稀疏数组键非整数")
                sparse[key] = self.read_value()
            if self.pos >= self.n or self.data[self.pos] != ord("@"):
                raise IDBFormatError("v8 稀疏数组未闭合")
            self.pos += 1   # consume '@'
            self._varint()  # 属性数
            self._varint()  # 元素数
            return [sparse[i] if i in sparse else None for i in range(length)]
        if ch == "D":
            return struct.unpack("<d", self._take(8))[0]
        raise IDBFormatError(f"v8 未知 tag 0x{tag:02x} 于位置 {self.pos - 1}")


def v8_deserialize(data: bytes) -> Any:
    """反序列化 V8 ValueSerializer 字节流为 Python 对象。"""
    return _V8Deserializer(data).read_value()


# ==================== blob 入口 ====================

def _locate_v8_envelope(payload: bytes) -> int:
    """定位 V8 版本信封起点（0xFF + version varint）。"""
    for i in range(len(payload) - 1):
        if payload[i] != 0xFF:
            continue
        version = payload[i + 1]
        if _V8_ENVELOPE_MIN <= version <= _V8_ENVELOPE_MAX:
            return i
    raise IDBFormatError("未找到 V8 信封")


def decode_blob(raw: bytes) -> Dict[str, Any]:
    """解码一个 IndexedDB blob 文件为 Python dict。

    校验外层压缩头 → Snappy 解压 → 定位 V8 信封 → 反序列化。任何一步失败
    抛 IDBFormatError。
    """
    if len(raw) < len(_BLOB_MAGIC):
        raise IDBFormatError("blob 过短")
    if raw[:3] != _BLOB_MAGIC:
        raise IDBFormatError(f"blob 压缩头非预期: {raw[:3]!r}")
    try:
        payload = snappy_decompress(raw[3:])
    except IDBFormatError:
        raise
    except (struct.error, IndexError, ValueError) as e:
        raise IDBFormatError(f"snappy 解压失败: {e}") from e
    start = _locate_v8_envelope(payload)
    try:
        value = v8_deserialize(payload[start:])
    except IDBFormatError:
        raise
    except (struct.error, UnicodeDecodeError, IndexError) as e:
        raise IDBFormatError(f"v8 反序列化失败: {e}") from e
    if not isinstance(value, dict):
        raise IDBFormatError("blob 根节点非对象")
    return value


# ==================== 结构化提取 ====================

def is_wechat_url(url: Any) -> bool:
    """hostname 精确匹配 mp.weixin.qq.com（与 ima_ax_extractor 同口径）。

    供入库前白名单校验复用——子串匹配可被 /path?redirect=mp.weixin.qq.com 绕过。
    """
    if not isinstance(url, str):
        return False
    try:
        return urlparse(url).hostname == _WECHAT_HOST
    except ValueError:
        return False


def _to_yymmdd(year: int, month: int, day: int) -> Optional[str]:
    """校验真实日历日期并格式化为 YYMMDD；非法日期返回 None。"""
    try:
        date(year, month, day)
    except (ValueError, OverflowError):
        return None
    return f"{year % 100:02d}{month:02d}{day:02d}"


def parse_publish_date(introduction: Any,
                       create_time_ms: Optional[int] = None) -> Optional[str]:
    """从条目 introduction 解析发布日期为 YYMMDD。

    支持两种文案（微信按文章新旧切换展示格式）：
      - 「发布时间: 2026年11月30日 19:44」——直接取用；
      - 「发布时间: 8月18日 18:07」——省略年份，须传 create_time_ms（条目入库
        时间，毫秒）锚定年份；不传则不解析（避免猜错年份写脏 DB）。
    相对时间（「4小时前」）、斜杠格式（「2/9 16:47」）与无发布时间字段的
    条目一律返回 None——交由保存器的日期兜底链处理，绝不硬猜。
    """
    if not isinstance(introduction, str):
        return None
    m = _PUBLISH_DATE_RE.search(introduction)
    if m:
        return _to_yymmdd(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    m = _PUBLISH_DATE_NO_YEAR_RE.search(introduction)
    if not m or create_time_ms is None:
        return None
    month, day = int(m.group(1)), int(m.group(2))
    try:
        anchor = datetime.fromtimestamp(create_time_ms / 1000)
    except (OverflowError, OSError, TypeError, ValueError):
        return None
    # 出版必不晚于入库：若 (月,日) 晚于入库日的 (月,日)，出版在上一年
    year = anchor.year if (month, day) <= (anchor.month, anchor.day) else anchor.year - 1
    return _to_yymmdd(year, month, day)


def _unwrap(value: Dict[str, Any]) -> Dict[str, Any]:
    """剥缓存信封：真实 blob 根为 {"value": {...}, "expiresAt": ...}。

    兼容裸数据（无信封）以便测试与未来格式微调；信封存在但 value 非 dict
    视为格式错误。
    """
    if "value" in value:
        inner = value["value"]
        if not isinstance(inner, dict):
            raise IDBFormatError("blob 信封 value 非对象")
        return inner
    return value


def _root_folder(value: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """返回根目录 folder（key == folder.knowledgeBaseId），找不到返回 None。"""
    folders = _unwrap(value).get("folders")
    if not isinstance(folders, dict):
        return None
    for fid, folder in folders.items():
        if isinstance(folder, dict) and folder.get("knowledgeBaseId") == fid:
            return folder
    return None


def extract_articles(value: Dict[str, Any],
                     include_subfolders: bool = True) -> List[Dict[str, Any]]:
    """从解码后的 blob 提取公众号文章条目。

    仅保留 mediaType==6 且 sourcePath 为合法微信 URL 的条目。返回字段：
      title / url / kb_name / folder_id / is_root / create_time / publish_date
    """
    folders = _unwrap(value).get("folders")
    if not isinstance(folders, dict):
        raise IDBFormatError("blob 缺少 folders 结构")
    articles: List[Dict[str, Any]] = []
    for fid, folder in folders.items():
        if not isinstance(folder, dict):
            continue
        if not include_subfolders and folder.get("knowledgeBaseId") != fid:
            continue
        kb_name = ""
        basic = folder.get("basicInfo")
        if isinstance(basic, dict) and isinstance(basic.get("name"), str):
            kb_name = basic["name"]
        items = folder.get("list")
        if not isinstance(items, list):
            continue
        is_root = folder.get("knowledgeBaseId") == fid
        for item in items:
            if not isinstance(item, dict):
                continue
            if item.get("mediaType") != _WECHAT_ARTICLE_MEDIA_TYPE:
                continue
            url = item.get("sourcePath")
            if not isinstance(url, str) or not is_wechat_url(url):
                continue
            create_time = item.get("createTime")
            try:
                create_time = int(float(create_time)) if create_time is not None else 0
            except (TypeError, ValueError):
                create_time = 0
            articles.append({
                "title": item.get("title") or "",
                "url": url,
                "kb_name": kb_name,
                "folder_id": fid,
                "is_root": is_root,
                "create_time": create_time,
                "publish_date": parse_publish_date(
                    item.get("introduction"), create_time_ms=create_time),
            })
    # 保持列表原序（IMA 按时间倒序展示，根目录条目在前、子文件夹在后）——
    # 调用方的回落判定依赖 is_root 分组的连续性，不在此重排
    return articles


def is_truncated_root(value: Dict[str, Any]) -> bool:
    """根目录列表是否「未取完」（isEnd is False → 缓存外还有更早条目）。"""
    root = _root_folder(value)
    return bool(root) and root.get("isEnd") is False
