"""合成 IMA IndexedDB blob 构造器（测试夹具）。

按实测格式生成与真实 IMA 缓存同构的 blob，供 ima_idb_decoder 的单元测试
使用——不在仓库里提交任何真实 IMA 数据（含用户文章标题/URL）。

编码端在此**独立实现**（不复用被测的 ima_idb_decoder），与解码端互为对照，
避免「自己编自己解」的循环验证。

真实格式（2026-12-04 spike 实测）：
  [0:3]  Blink IndexedDB 外层压缩头：0xFF 0x11 0x02
  [3:]   Snappy 压缩块；解压后为
         0xFF 0x15 0xFE <8B 全零> 0xFF 0x10 <V8 ValueSerializer 字节流>
"""
import struct


def _varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _zigzag(n: int) -> int:
    return (n << 1) ^ (n >> 63) if n < 0 else (n << 1)


def v8_serialize(value) -> bytes:
    """V8 ValueSerializer 字节流（覆盖 IMA 缓存实际用到的类型子集）。"""
    if value is None:
        return b"0"
    if value is True:
        return b"T"
    if value is False:
        return b"F"
    if isinstance(value, str):
        # 含非 latin1 字符走 TwoByteString（UTF-16LE），否则 OneByteString
        try:
            raw = value.encode("latin1")
            return b'"' + _varint(len(raw)) + raw
        except UnicodeEncodeError:
            raw = value.encode("utf-16le")
            return b"c" + _varint(len(raw)) + raw
    if isinstance(value, bool):
        return b"T" if value else b"F"
    if isinstance(value, int):
        return b"I" + _varint(_zigzag(value))
    if isinstance(value, float):
        return b"N" + struct.pack("<d", value)
    if isinstance(value, list):
        out = b"A" + _varint(len(value))
        for item in value:
            out += v8_serialize(item)
        out += b"$" + _varint(0) + _varint(len(value))
        return out
    if isinstance(value, dict):
        out = b"o"
        for k, v in value.items():
            out += v8_serialize(str(k)) + v8_serialize(v)
        out += b"{" + _varint(0)
        return out
    raise TypeError(f"unsupported type for v8_serialize: {type(value)!r}")


def snappy_compress(src: bytes) -> bytes:
    """最小 Snappy 块压缩器：varint(原文长度) + 单条 literal。

    literal tag 规范：低 2 位为 00，高 6 位存 len-1（<60 直存；60..63 表示
    后随 1~4 字节小端 len-1）。仅用于构造测试输入（不追求压缩率）；解压端
    对 copy tag 的处理由 test_idb_decoder 里按规范手写的字节流覆盖。
    """
    n = len(src)
    ln = n - 1
    if ln < 60:
        tag = bytes([ln << 2])
    elif ln < 256:
        tag = bytes([60 << 2, ln])
    elif ln < 65536:
        tag = bytes([61 << 2]) + struct.pack("<H", ln)
    elif ln < (1 << 24):
        tag = bytes([62 << 2]) + struct.pack("<I", ln)[:3]
    else:
        tag = bytes([63 << 2]) + struct.pack("<I", ln)
    return _varint(n) + tag + src


def build_blob(value: dict) -> bytes:
    """把缓存数据包进信封并序列化为与真实 IMA 缓存同构的完整 blob 字节。

    真实 blob 根是一层缓存信封 {"value": <数据>, "expiresAt": None}。
    """
    envelope = {"value": value, "expiresAt": None}
    payload = b"\xff\x15\xfe" + b"\x00" * 8 + b"\xff\x10" + v8_serialize(envelope)
    return b"\xff\x11\x02" + snappy_compress(payload)


def _article(title: str, url: str, folder_id: str, kb_id: str,
             media_type: int = 6, create_time: int = 1796000000000,
             introduction: str = "", source_name: str = "公众号") -> dict:
    return {
        "mediaId": f"wechatarticle_x_{abs(hash(title)) % 100000}",
        "title": title,
        "introduction": introduction,
        "sourceName": source_name,
        "updateTime": float(create_time),
        "mediaType": media_type,
        "createTime": str(create_time),
        "sourcePath": url,
        "mediaData": {"parseProgress": 1},
        "folderId": folder_id,
        "knowledgeBaseId": kb_id,
        "status": "finish",
    }


def _folder(kb_id: str, kb_name: str, items: list, is_end: bool,
            total_size: int = 0) -> dict:
    """folder 对象。kb_id 始终是**根**知识库 ID——与真实数据一致：子文件夹的
    knowledgeBaseId 也等于根 kbId，根/子只能靠「key 是否等于 knowledgeBaseId」区分。"""
    return {
        "list": items,
        "totalSize": total_size,
        "isEnd": is_end,
        "knowledgeBaseId": kb_id,
        "basicInfo": {"name": kb_name, "hasDeleted": False},
    }


def build_kb_blob(kb_id: str, kb_name: str, articles: list, is_end: bool = False,
                  total_size: int = 0, subfolders: dict = None,
                  subfolder_names: dict = None) -> bytes:
    """构造「单个知识库 + 可选子文件夹」的 blob。

    articles：[(title, url, create_time, introduction)] 元组列表（根目录）；
    subfolders：{folder_id: [(title, url, create_time, introduction), ...]}；
    subfolder_names：{folder_id: 子文件夹名}，缺省与根同名（真实数据的常见形态）——
    用于构造「子文件夹与别的知识库同名」的归属用例。
    """
    root_items = [
        _article(t, u, kb_id, kb_id, create_time=ct, introduction=intro)
        for t, u, ct, intro in articles
    ]
    folders = {kb_id: _folder(kb_id, kb_name, root_items, is_end, total_size)}
    for fid, items in (subfolders or {}).items():
        folders[fid] = _folder(
            kb_id, (subfolder_names or {}).get(fid, kb_name),
            [_article(t, u, fid, kb_id, create_time=ct, introduction=intro)
             for t, u, ct, intro in items],
            is_end=True,
        )
    return build_blob({"folderIds": list(folders.keys()), "folders": folders})
