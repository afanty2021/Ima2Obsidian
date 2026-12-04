"""ima_idb_decoder 单元测试：Snappy 解压 + V8 反序列化 + 结构化提取。

编码端用 tests/idb_builder（独立实现，不复用被测代码）生成与真实 IMA 缓存
同构的 blob；Snappy copy tag 与损坏输入用手写字节流钉死。
"""
import struct
from datetime import datetime

import pytest

from ima_idb_decoder import (
    IDBFormatError,
    decode_blob,
    extract_articles,
    is_truncated_root,
    parse_publish_date,
    snappy_decompress,
    v8_deserialize,
)
from tests.idb_builder import build_blob, build_kb_blob, v8_serialize

KB_ID = "7362981897726918"
WX = "https://mp.weixin.qq.com/s?__biz=MzE=&mid=1&idx=1&sn=abc"
WX2 = "https://mp.weixin.qq.com/s?__biz=MzI=&mid=2&idx=1&sn=def"
INTRO = ("# 某标题作者: 某公众号发布时间: 2026年11月30日 19:44发布地点: 山西"
         "正文开始……")


# ==================== Snappy ====================

def _varint(n: int) -> bytes:
    """LEB128（Snappy 规范要求的长度前缀编码）。"""
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _literal(payload: bytes) -> bytes:
    """Snappy literal tag + 数据（规范：len-1 存高 6 位，<60 直存）。"""
    assert len(payload) - 1 < 60
    return bytes([(len(payload) - 1) << 2]) + payload


def _copy1(offset: int, length: int) -> bytes:
    """Snappy 1 字节 copy：低 2 位=01，len-4 占 3 位，offset 高 3 位进 tag。"""
    assert 4 <= length <= 11 and offset < 2048
    tag = ((length - 4) << 2) | 0x01 | ((offset >> 3) & 0xE0)
    return bytes([tag, offset & 0xFF])


def _copy2(offset: int, length: int) -> bytes:
    """Snappy 2 字节 copy：低 2 位=10，len-1 占高 6 位，offset 小端 2 字节。"""
    assert 1 <= length <= 64 and offset < 65536
    return bytes([(length - 1) << 2 | 0x02]) + struct.pack("<H", offset)


def _copy4(offset: int, length: int) -> bytes:
    """Snappy 4 字节 copy：低 2 位=11，len-1 占高 6 位，offset 小端 4 字节。"""
    assert 1 <= length <= 64
    return bytes([(length - 1) << 2 | 0x03]) + struct.pack("<I", offset)


class TestSnappy:
    def test_roundtrip_literal_only(self):
        payload = b"hello ima" * 5   # 45 字节，literal 长度 < 60 可单 tag
        src = _varint(len(payload)) + _literal(payload)
        assert snappy_decompress(src) == payload

    def test_large_literal_multibyte_length(self):
        # 原文 200 字节：varint 占 2 字节；literal 长度字段走 tag 60（后随 1 字节 len-1）
        payload = bytes(range(256))[:200]
        src = _varint(len(payload)) + bytes([60 << 2, 199]) + payload
        assert snappy_decompress(src) == payload

    def test_split_literals_concatenate(self):
        a, b = b"first-" * 8, b"second" * 10   # 各 48 / 60 字节，60 需用 tag 60 编码
        src = _varint(len(a) + len(b)) + _literal(a) + bytes([60 << 2, len(b) - 1]) + b
        assert snappy_decompress(src) == a + b

    def test_one_byte_copy_tag(self):
        block = b"abc" * 3
        payload = block + b"abc" * 3   # 第二段由 copy(offset=9, len=9) 回引生成
        src = _varint(len(payload)) + _literal(block) + _copy1(9, 9)
        assert snappy_decompress(src) == payload

    def test_one_byte_copy_overlapping_rle(self):
        # offset=1 重叠回引 = RLE：literal "a" + copy(offset=1,len=11) → 12 个 a
        payload = b"a" * 12
        src = _varint(len(payload)) + _literal(b"a") + _copy1(1, 11)
        assert snappy_decompress(src) == payload

    def test_two_byte_copy_tag(self):
        block = b"0123456789" * 4
        payload = block + b"0123456789" * 4   # copy(offset=40, len=40)
        src = _varint(len(payload)) + bytes([60 << 2, len(block) - 1]) + block \
            + _copy2(len(block), len(block))
        assert snappy_decompress(src) == payload

    def test_four_byte_copy_tag(self):
        block = b"XYZ" * 20
        payload = block + block
        src = _varint(len(payload)) + bytes([60 << 2, len(block) - 1]) + block \
            + _copy4(len(block), len(block))
        assert snappy_decompress(src) == payload

    def test_truncated_input_raises(self):
        with pytest.raises(ValueError):
            snappy_decompress(_varint(5) + bytes([4 << 2]) + b"ab")   # 声明 5 只给 2

    def test_bad_offset_raises(self):
        # copy offset 超过已输出长度（尚未输出任何字节就回引 9）
        with pytest.raises(ValueError):
            snappy_decompress(_varint(9) + _copy1(9, 9))

    def test_zero_offset_raises(self):
        with pytest.raises(ValueError):
            snappy_decompress(_varint(9) + _literal(b"ab") + _copy1(0, 9))

    def test_empty_input_raises(self):
        with pytest.raises(ValueError):
            snappy_decompress(b"")

    def test_literal_length_field_truncated_raises(self):
        # tag 61（后随 2 字节长度）但流在此结束
        with pytest.raises(ValueError):
            snappy_decompress(_varint(10) + bytes([61 << 2]))

    def test_value_error_subclass_is_format_error(self):
        with pytest.raises(IDBFormatError):
            snappy_decompress(b"")


# ==================== V8 反序列化 ====================

class TestV8Deserialize:
    @pytest.mark.parametrize("value", [
        None, True, False, 0, 1, -1, 42, -12345, 2**31 - 1, -(2**31),
        3.14, -0.5, 1e300, "", "ascii string",
        "中文标题：另一个神级 AI 框架", "emoji 🚀 标题",
        [], [1, 2, 3], ["a", "b"], [[1, 2], [3, 4]],
        {}, {"k": "v"}, {"nested": {"deep": [1, "two", None, False]}},
        {"int": 5, "float": 1.5, "str": "s", "list": [], "null": None},
    ])
    def test_roundtrip(self, value):
        assert v8_deserialize(v8_serialize(value)) == value

    def test_object_key_order_preserved(self):
        keys = ["z", "a", "m", "b"]
        assert list(v8_deserialize(v8_serialize({k: 1 for k in keys})).keys()) == keys

    def test_trailing_bytes_ignored(self):
        raw = v8_serialize({"a": 1}) + b"\x00\x00garbage"
        assert v8_deserialize(raw) == {"a": 1}

    def test_unknown_tag_raises(self):
        with pytest.raises(IDBFormatError):
            v8_deserialize(b"\x7e")   # '~' 不是合法 tag

    def test_truncated_string_raises(self):
        with pytest.raises(IDBFormatError):
            v8_deserialize(b'"' + bytes([10]) + b"short")   # 声明 10 字节只有 5


# ==================== decode_blob ====================

class TestDecodeBlob:
    def test_roundtrip_full_blob(self):
        """decode_blob 返回**带信封**的根（与真实 blob 一致），由 extract_articles 负责剥。"""
        value = {"folderIds": [KB_ID], "folders": {KB_ID: {"list": [], "isEnd": True}}}
        assert decode_blob(build_blob(value)) == {"value": value, "expiresAt": None}

    def test_envelope_value_not_dict_raises(self):
        with pytest.raises(IDBFormatError):
            extract_articles({"value": [1, 2], "expiresAt": None})

    def test_bare_data_without_envelope_accepted(self):
        """兼容无信封的裸数据（测试/未来格式微调）。"""
        val = {"folders": {KB_ID: {"knowledgeBaseId": KB_ID, "isEnd": True, "list": []}}}
        assert extract_articles(val) == []

    def test_bad_magic_raises(self):
        with pytest.raises(IDBFormatError):
            decode_blob(b"\xff\x11\x03" + b"rest")

    def test_too_short_raises(self):
        with pytest.raises(IDBFormatError):
            decode_blob(b"\xff\x11")

    def test_truncated_file_raises(self):
        """半写入 blob：文件尾被截断 → Snappy 长度校验必须拦截。"""
        raw = build_blob({"a": 1, "b": "c" * 20})
        for cut in (1, 5, len(raw) // 2):
            with pytest.raises(IDBFormatError):
                decode_blob(raw[:-cut])

    def test_corrupt_v8_stream_raises(self):
        """破坏 V8 数据区（非填充区）：对象内容错位 → 必须抛错而非产出半截数据。"""
        raw = bytearray(build_blob({"a": 1, "b": "hello"}))
        # V8 流紧随 Snappy 载荷；定位到最后一段 literal 数据并破坏对象结尾标记 '{'
        idx = raw.rindex(ord("{"))
        raw[idx] = 0x7E   # 换成非法 tag
        with pytest.raises(IDBFormatError):
            decode_blob(bytes(raw))

    def test_declared_length_mismatch_raises(self):
        """Snappy 头声明长度与实得不符（半写入的典型形态）。"""
        raw = build_blob({"a": 1})
        body = bytearray(raw[3:])
        body[0] += 1   # varint 声明长度 +1
        with pytest.raises(IDBFormatError):
            decode_blob(raw[:3] + bytes(body))

    def test_padding_bytes_are_ignored(self):
        """Blink 头后的 8 字节填充不参与解析：改它不应影响结果（非数据区）。"""
        raw = bytearray(build_blob({"a": 1}))
        for i in range(5, 11):
            raw[i] ^= 0xFF
        assert decode_blob(bytes(raw)) == {"value": {"a": 1}, "expiresAt": None}

    def test_real_ima_shape(self):
        """与真实 IMA 缓存同构的嵌套结构（信封 + folderIds + folders + basicInfo）。"""
        raw = build_kb_blob(KB_ID, "AI", [("标题", WX, 1796000000000, INTRO)])
        val = decode_blob(raw)
        assert set(val.keys()) == {"value", "expiresAt"}
        data = val["value"]
        assert data["folderIds"] == [KB_ID]
        folder = data["folders"][KB_ID]
        assert folder["knowledgeBaseId"] == KB_ID
        assert folder["basicInfo"]["name"] == "AI"
        assert len(folder["list"]) == 1


# ==================== parse_publish_date ====================

class TestParsePublishDate:
    def test_half_width_colon(self):
        assert parse_publish_date("发布时间: 2026年11月30日 19:44") == "261130"

    def test_full_width_colon(self):
        assert parse_publish_date("发布时间：2026年11月30日") == "261130"

    def test_single_digit_month_and_day(self):
        assert parse_publish_date("发布时间: 2025年1月5日 08:00") == "250105"

    def test_no_space_after_colon(self):
        assert parse_publish_date("发布时间:2024年12月31日") == "241231"

    def test_no_date_returns_none(self):
        assert parse_publish_date("# 只有标题，没有日期") is None

    def test_empty_returns_none(self):
        assert parse_publish_date("") is None

    def test_none_returns_none(self):
        assert parse_publish_date(None) is None

    def test_non_string_returns_none(self):
        assert parse_publish_date(12345) is None

    def test_prefers_first_occurrence(self):
        txt = "发布时间: 2026年1月2日 …… 引用：发布时间: 2020年3月4日"
        assert parse_publish_date(txt) == "260102"

    def test_real_intro_sample(self):
        assert parse_publish_date(INTRO) == "261130"


class TestParsePublishDateNoYear:
    """省略年份文案（微信对近期文章的展示格式）：须由 createTime 锚定年份。"""

    @staticmethod
    def _ms(date_str: str) -> int:
        """'2026-08-22' → 当地正午的毫秒时间戳（锚点只需日期粒度）。"""
        dt = datetime.strptime(date_str, "%Y-%m-%d").replace(hour=12)
        return int(dt.timestamp() * 1000)

    def test_same_year_when_publish_not_after_ingest(self):
        # 8月18日 入库于 2026-08-22 → 2026
        assert parse_publish_date("发布时间: 8月18日 18:07", create_time_ms=self._ms("2026-08-22")) == "260818"

    def test_previous_year_when_month_day_after_ingest(self):
        # 12月25日 入库于 2026-04-01 → 出版在 2025-12-25（跨年取上一年）
        assert parse_publish_date("发布时间: 12月25日 09:00", create_time_ms=self._ms("2026-04-01")) == "251225"

    def test_boundary_same_month_day_is_same_year(self):
        # 入库当日出版：(月,日) 相等 → 同年（不取上一年）
        assert parse_publish_date("发布时间: 8月22日 08:00", create_time_ms=self._ms("2026-08-22")) == "260822"

    def test_boundary_next_day_is_previous_year(self):
        # (月,日) 晚于入库日 → 上一年
        assert parse_publish_date("发布时间: 8月23日 08:00", create_time_ms=self._ms("2026-08-22")) == "250823"

    def test_no_anchor_returns_none(self):
        """不传 createTime 时省略年份文案不解析——绝不猜年份。"""
        assert parse_publish_date("发布时间: 8月18日 18:07") is None

    def test_full_year_ignores_anchor(self):
        """带年份文案以文案为准，锚点年份错误也不影响。"""
        assert parse_publish_date("发布时间: 2024年1月2日", create_time_ms=self._ms("2026-08-22")) == "240102"

    def test_relative_time_returns_none(self):
        """真实数据形态：「4小时前」「12小时前」无锚点可还原。"""
        for txt in ("发布时间: 4小时前", "发布时间: 12小时前", "发布时间: 3天前"):
            assert parse_publish_date(txt, create_time_ms=self._ms("2026-08-22")) is None

    def test_slash_format_returns_none(self):
        """真实数据形态：「2/9 16:47」斜杠格式不解析（月/日歧义）。"""
        assert parse_publish_date("发布时间: 2/9 16:47", create_time_ms=self._ms("2026-08-22")) is None

    def test_no_publish_field_returns_none(self):
        """真实数据形态：introduction 无「发布时间」字段（作者后直接进正文）。"""
        assert parse_publish_date("# 标题: 某文作者: 某号在我的建议下，朋友Z君……", create_time_ms=self._ms("2026-08-22")) is None

    def test_invalid_anchor_returns_none(self):
        assert parse_publish_date("发布时间: 8月18日", create_time_ms="not-a-number") is None

    def test_invalid_calendar_date_returns_none(self):
        assert parse_publish_date("发布时间: 13月40日", create_time_ms=self._ms("2026-08-22")) is None

    def test_extract_articles_passes_create_time_as_anchor(self):
        val = {"folders": {KB_ID: {
            "knowledgeBaseId": KB_ID, "isEnd": True, "basicInfo": {"name": "AI"},
            "list": [{"mediaType": 6, "title": "t", "sourcePath": WX,
                      "createTime": str(self._ms("2026-08-22")),
                      "introduction": "发布时间: 8月18日 18:07"}]}}}
        assert extract_articles(val)[0]["publish_date"] == "260818"


# ==================== extract_articles / is_truncated_root ====================

class TestExtractArticles:
    def test_root_only_filters_non_wechat_media_types(self):
        raw = build_kb_blob(KB_ID, "AI", [
            ("文章甲", WX, 1796000000000, INTRO),
            ("文章乙", WX2, 1796000001000, "发布时间: 2026年12月1日"),
        ])
        val = decode_blob(raw)
        # 混入文件夹(99)与 PDF(1) 条目
        val["value"]["folders"][KB_ID]["list"].append(
            {"mediaType": 99, "title": "某文件夹", "sourcePath": "", "createTime": "1",
             "knowledgeBaseId": KB_ID, "folderId": KB_ID})
        val["value"]["folders"][KB_ID]["list"].append(
            {"mediaType": 1, "title": "某PDF", "sourcePath": "https://x/y.pdf", "createTime": "1",
             "knowledgeBaseId": KB_ID, "folderId": KB_ID})
        arts = extract_articles(val)
        assert [a["title"] for a in arts] == ["文章甲", "文章乙"]
        assert all(a["is_root"] for a in arts)
        assert all(a["kb_name"] == "AI" for a in arts)
        assert arts[0]["url"] == WX
        assert arts[0]["publish_date"] == "261130"
        assert arts[1]["publish_date"] == "261201"

    def test_non_wechat_url_in_media_type_6_is_dropped(self):
        val = {"folders": {KB_ID: {
            "knowledgeBaseId": KB_ID, "isEnd": True,
            "basicInfo": {"name": "AI"},
            "list": [
                {"mediaType": 6, "title": "真文章", "sourcePath": WX, "createTime": "1"},
                {"mediaType": 6, "title": "伪装", "sourcePath": "https://evil.com/x", "createTime": "1"},
                {"mediaType": 6, "title": "绕过", "sourcePath": "https://e.com/r?u=mp.weixin.qq.com", "createTime": "1"},
                {"mediaType": 6, "title": "空", "sourcePath": "", "createTime": "1"},
            ]}}}
        assert [a["title"] for a in extract_articles(val)] == ["真文章"]

    def test_subfolders_included_by_default(self):
        raw = build_kb_blob(KB_ID, "Invest", [("根文章", WX, 1796000000000, "")],
                            subfolders={"folder_1": [("子文章", WX2, 1796000001000, "")]})
        arts = extract_articles(decode_blob(raw))
        assert {a["title"] for a in arts} == {"根文章", "子文章"}
        sub = next(a for a in arts if a["title"] == "子文章")
        assert sub["is_root"] is False
        assert sub["folder_id"] == "folder_1"

    def test_subfolders_excluded_when_disabled(self):
        raw = build_kb_blob(KB_ID, "Invest", [("根文章", WX, 1796000000000, "")],
                            subfolders={"folder_1": [("子文章", WX2, 1796000001000, "")]})
        arts = extract_articles(decode_blob(raw), include_subfolders=False)
        assert [a["title"] for a in arts] == ["根文章"]

    def test_missing_folders_raises(self):
        with pytest.raises(IDBFormatError):
            extract_articles({"something_else": 1})

    def test_folders_not_dict_raises(self):
        with pytest.raises(IDBFormatError):
            extract_articles({"folders": [1, 2, 3]})

    def test_folder_without_knowledge_base_id_treated_as_subfolder(self):
        val = {"folders": {"folder_x": {"list": [], "isEnd": True, "basicInfo": {}}}}
        assert extract_articles(val) == []
        assert is_truncated_root(val) is False

    def test_missing_publish_date_is_none(self):
        val = {"folders": {KB_ID: {
            "knowledgeBaseId": KB_ID, "isEnd": True, "basicInfo": {"name": "AI"},
            "list": [{"mediaType": 6, "title": "t", "sourcePath": WX, "createTime": "1"}]}}}
        assert extract_articles(val)[0]["publish_date"] is None

    def test_create_time_coerced_to_int(self):
        val = {"folders": {KB_ID: {
            "knowledgeBaseId": KB_ID, "isEnd": True, "basicInfo": {"name": "AI"},
            "list": [{"mediaType": 6, "title": "t", "sourcePath": WX, "createTime": "1796000000000"}]}}}
        assert extract_articles(val)[0]["create_time"] == 1796000000000


class TestIsTruncatedRoot:
    def _val(self, is_end):
        return {"folders": {KB_ID: {
            "knowledgeBaseId": KB_ID, "isEnd": is_end, "list": [], "basicInfo": {}}}}

    def test_is_end_false_means_truncated(self):
        assert is_truncated_root(self._val(False)) is True

    def test_is_end_true_means_complete(self):
        assert is_truncated_root(self._val(True)) is False

    def test_missing_is_end_treated_complete(self):
        val = {"folders": {KB_ID: {"knowledgeBaseId": KB_ID, "list": [], "basicInfo": {}}}}
        assert is_truncated_root(val) is False

    def test_no_root_folder_returns_false(self):
        assert is_truncated_root({"folders": {"folder_x": {"isEnd": False, "list": []}}}) is False
