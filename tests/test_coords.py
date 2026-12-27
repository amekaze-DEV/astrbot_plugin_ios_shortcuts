"""坐标系转换测试（P3）：WGS84 / GCJ-02 / BD-09 / BD09MC。"""

from __future__ import annotations

import pytest
from astrbot_plugin_ios_shortcuts.core.coords import (
    bd09_to_gcj02,
    bd09ll_to_bd09mc,
    bd09mc_to_bd09ll,
    convert,
    gcj02_to_bd09,
    gcj02_to_wgs84,
    out_of_china,
    wgs84_to_gcj02,
)


def test_out_of_china():
    assert out_of_china(48.8566, 2.3522) is True  # 巴黎
    assert out_of_china(39.9042, 116.4074) is False  # 北京
    # 境外坐标不做 GCJ-02 偏移
    assert wgs84_to_gcj02(48.8566, 2.3522) == (48.8566, 2.3522)
    assert gcj02_to_wgs84(48.8566, 2.3522) == (48.8566, 2.3522)


def test_wgs84_gcj02_roundtrip_and_magnitude():
    lat, lng = 39.9042, 116.4074
    glat, glng = wgs84_to_gcj02(lat, lng)
    # 北京地区偏移量级：纬度约 +0.0012 度，经度约 +0.0062 度（数百米）
    assert 0.0008 < glat - lat < 0.0020
    assert 0.0030 < glng - lng < 0.0080
    back = gcj02_to_wgs84(glat, glng)
    assert abs(back[0] - lat) < 1e-6
    assert abs(back[1] - lng) < 1e-6


def test_gcj02_bd09_roundtrip():
    lat, lng = 30.247, 120.149
    blat, blng = gcj02_to_bd09(lat, lng)
    assert 0.0055 < blng - lng < 0.0075
    assert 0.0050 < blat - lat < 0.0070
    glat, glng = bd09_to_gcj02(blat, blng)
    assert abs(glat - lat) < 1e-5
    assert abs(glng - lng) < 1e-5


def test_bd09mc_roundtrip_and_known_range():
    # 天安门附近 BD09 坐标 → 墨卡托 → 回来
    lat, lng = 39.915, 116.404
    x, y = bd09ll_to_bd09mc(lat, lng)
    assert 1.29e7 < x < 1.30e7
    assert 4.80e6 < y < 4.86e6
    rlat, rlng = bd09mc_to_bd09ll(x, y)
    assert abs(rlat - lat) < 1e-4
    assert abs(rlng - lng) < 1e-4


def test_bd09mc_from_real_share_page_point():
    # 实测百度分享落地页内嵌 point：13284685.93, 4172346.77（浙江天台山附近）
    lat, lng = bd09mc_to_bd09ll(13284685.93, 4172346.77)
    assert 34.8 < lat < 35.8
    assert 118.5 < lng < 120.2


def test_convert_dispatch_roundtrip_and_rounding():
    lat, lng = 30.247123456, 120.149876543
    blat, blng = convert(lat, lng, "gcj02", "bd09")
    back = convert(blat, blng, "bd09", "gcj02")
    assert abs(back[0] - lat) < 1e-5
    assert abs(back[1] - lng) < 1e-5
    # 保留 6 位小数
    assert convert(lat, lng, "gcj02", "gcj02") == (30.247123, 120.149877)
    # wgs84 → bd09（经 gcj02 中转）
    blat2, blng2 = convert(lat, lng, "wgs84", "bd09")
    assert isinstance(blat2, float) and isinstance(blng2, float)
    with pytest.raises(ValueError):
        convert(lat, lng, "gcj02", "unknown")
    with pytest.raises(ValueError):
        convert(lat, lng, "unknown", "gcj02")
