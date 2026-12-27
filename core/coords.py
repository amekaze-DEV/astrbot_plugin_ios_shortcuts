"""坐标系互转：GCJ-02（火星/高德/腾讯）、BD-09（百度）、WGS-84（GPS）。

约定：
    - 所有函数入参与返回均为 (lat, lng) 顺序（纬度在前，经度在后）。
    - convert() 返回值统一保留 6 位小数（约 0.1 米精度，满足地图 Deep Link 精度需要）。
    - 境外坐标不进行 GCJ-02 偏移（out_of_china 粗判）。
"""

from __future__ import annotations

import math

# 常见坐标转换常量（GCJ-02 标准算法）
_A = 6378245.0
_EE = 0.00669342162296594323
_X_PI = math.pi * 3000.0 / 180.0

# 百度墨卡托（BD09MC）→ BD09LL 分段系数
_MCBAND = [12890594.86, 8362377.87, 5591021.0, 3481989.83, 1678043.12, 0.0]
_MC2LL = [
    [
        1.410526172116255e-8,
        0.00000898305509648872,
        -1.9939833816331,
        200.9824383106796,
        -187.2403703815547,
        91.6087516669843,
        -23.38765649603339,
        2.57121317296198,
        -0.03801003308653,
        17337981.2,
    ],
    [
        -7.435856389565537e-9,
        0.000008983055097726239,
        -0.78625201886289,
        96.32687599759846,
        -1.85204757529826,
        -59.36935905485877,
        47.40033549296737,
        -16.50741931063887,
        2.28786674699375,
        10260144.86,
    ],
    [
        -3.030883460898826e-8,
        0.00000898305509983578,
        0.30071316287616,
        59.74293618442277,
        7.357984074871,
        -25.38371002664745,
        13.45380521110908,
        -3.29883767235584,
        0.32710905363475,
        6856817.37,
    ],
    [
        -1.981981304930552e-8,
        0.000008983055099779535,
        0.03278182852591,
        40.31678527705744,
        0.65659298677277,
        -4.44255534477492,
        0.85341911805263,
        0.12923347998204,
        -0.04625736007561,
        4482777.06,
    ],
    [
        3.09191371068437e-9,
        0.000008983055096812155,
        0.00006995724062,
        23.10934304144901,
        -0.00023663490511,
        -0.6321817810242,
        -0.00663494467273,
        0.03430082397953,
        -0.00466043876332,
        2555164.4,
    ],
    [
        2.890871144776878e-9,
        0.000008983055095805407,
        -3.068298e-8,
        7.47137025468032,
        -0.00000353937994,
        -0.02145144861037,
        -0.00001234426596,
        0.00010322952773,
        -0.00000323890364,
        826088.5,
    ],
]

# BD09LL → BD09MC 分段系数（用于测试往返与反向需求）
_LLBAND = [75.0, 60.0, 45.0, 30.0, 15.0, 0.0]
_LL2MC = [
    [
        -0.0015702102444,
        111320.7020616939,
        1704480524535203.0,
        -10338987376042340.0,
        26112667856603880.0,
        -35149669176653700.0,
        26595700718403920.0,
        -10725012454188240.0,
        1800819912950474.0,
        82.5,
    ],
    [
        0.0008277824516172526,
        111320.7020463578,
        647795574.6671607,
        -4082003173.641316,
        10774905663.51142,
        -15171875531.51559,
        12053065338.62167,
        -5124939663.577472,
        913311935.9512032,
        67.5,
    ],
    [
        0.00337398766765,
        111320.7020202162,
        4481351.045890365,
        -23393751.19931662,
        79682215.47186455,
        -115964993.2797253,
        97236711.15602145,
        -43661946.33752821,
        8477230.501135234,
        52.5,
    ],
    [
        0.00220636496208,
        111320.7020209128,
        51751.86112841131,
        3796837.749470245,
        992013.7397791013,
        -1221952.21711287,
        1340652.697009075,
        -620943.6990984312,
        144416.9293806241,
        37.5,
    ],
    [
        -0.0003441963504368392,
        111320.7020576856,
        278.2353980772752,
        2485758.690035394,
        6070.750963243378,
        54821.18345352118,
        9540.606633304236,
        -2710.55326746645,
        1405.483844121726,
        22.5,
    ],
    [
        -0.0003218135878613132,
        111320.7020701615,
        0.00369383431289,
        823725.6402795718,
        0.46104986909093,
        2351.343141331292,
        1.58060784298199,
        8.77738589078284,
        0.37238884252424,
        7.45,
    ],
]


def out_of_china(lat: float, lng: float) -> bool:
    """粗略判断是否在中国大陆范围之外（用于跳过 GCJ-02 偏移）。"""
    return not (72.004 <= lng <= 137.8347 and 0.8293 <= lat <= 55.8271)


def _transform_lat(x: float, y: float) -> float:
    ret = (
        -100.0 + 2.0 * x + 3.0 * y + 0.2 * y * y + 0.1 * x * y + 0.2 * math.sqrt(abs(x))
    )
    ret += (
        (20.0 * math.sin(6.0 * x * math.pi) + 20.0 * math.sin(2.0 * x * math.pi))
        * 2.0
        / 3.0
    )
    ret += (
        (20.0 * math.sin(y * math.pi) + 40.0 * math.sin(y / 3.0 * math.pi)) * 2.0 / 3.0
    )
    ret += (
        (160.0 * math.sin(y / 12.0 * math.pi) + 320.0 * math.sin(y * math.pi / 30.0))
        * 2.0
        / 3.0
    )
    return ret


def _transform_lng(x: float, y: float) -> float:
    ret = 300.0 + x + 2.0 * y + 0.1 * x * x + 0.1 * x * y + 0.1 * math.sqrt(abs(x))
    ret += (
        (20.0 * math.sin(6.0 * x * math.pi) + 20.0 * math.sin(2.0 * x * math.pi))
        * 2.0
        / 3.0
    )
    ret += (
        (20.0 * math.sin(x * math.pi) + 40.0 * math.sin(x / 3.0 * math.pi)) * 2.0 / 3.0
    )
    ret += (
        (150.0 * math.sin(x / 12.0 * math.pi) + 300.0 * math.sin(x / 30.0 * math.pi))
        * 2.0
        / 3.0
    )
    return ret


def _delta(lat: float, lng: float) -> tuple[float, float]:
    dlat = _transform_lat(lng - 105.0, lat - 35.0)
    dlng = _transform_lng(lng - 105.0, lat - 35.0)
    radlat = lat / 180.0 * math.pi
    magic = math.sin(radlat)
    magic = 1 - _EE * magic * magic
    sqrtmagic = math.sqrt(magic)
    dlat = (dlat * 180.0) / ((_A * (1 - _EE)) / (magic * sqrtmagic) * math.pi)
    dlng = (dlng * 180.0) / (_A / sqrtmagic * math.cos(radlat) * math.pi)
    return dlat, dlng


def wgs84_to_gcj02(lat: float, lng: float) -> tuple[float, float]:
    """WGS-84 → GCJ-02。"""
    if out_of_china(lat, lng):
        return lat, lng
    dlat, dlng = _delta(lat, lng)
    return lat + dlat, lng + dlng


def gcj02_to_wgs84(lat: float, lng: float) -> tuple[float, float]:
    """GCJ-02 → WGS-84（迭代反算，精度优于 1e-7 度）。"""
    if out_of_china(lat, lng):
        return lat, lng
    # 初次估计后迭代逼近，避免单步反算在纬度较高处产生数米误差
    wlat, wlng = lat, lng
    for _ in range(6):
        glat, glng = wgs84_to_gcj02(wlat, wlng)
        wlat += lat - glat
        wlng += lng - glng
    return wlat, wlng


def gcj02_to_bd09(lat: float, lng: float) -> tuple[float, float]:
    """GCJ-02 → BD-09。"""
    z = math.sqrt(lng * lng + lat * lat) + 0.00002 * math.sin(lat * _X_PI)
    theta = math.atan2(lat, lng) + 0.000003 * math.cos(lng * _X_PI)
    return z * math.sin(theta) + 0.006, z * math.cos(theta) + 0.0065


def bd09_to_gcj02(lat: float, lng: float) -> tuple[float, float]:
    """BD-09 → GCJ-02。"""
    x = lng - 0.0065
    y = lat - 0.006
    z = math.sqrt(x * x + y * y) - 0.00002 * math.sin(y * _X_PI)
    theta = math.atan2(y, x) - 0.000003 * math.cos(x * _X_PI)
    return z * math.sin(theta), z * math.cos(theta)


def _poly_lat(v: float, c: list[float]) -> float:
    """百度分段六次多项式（v 已按各段 c[9] 归一）。"""
    t = v
    return (
        c[2]
        + c[3] * t
        + c[4] * t**2
        + c[5] * t**3
        + c[6] * t**4
        + c[7] * t**5
        + c[8] * t**6
    )


def bd09ll_to_bd09mc(lat: float, lng: float) -> tuple[float, float]:
    """百度经纬度 → 百度墨卡托米坐标（BD09MC），返回 (x, y)。"""
    lng = min(max(lng, -180.0), 180.0)
    lat = min(max(lat, -74.0), 74.0)
    abs_lng = abs(lng)
    abs_lat = abs(lat)
    coeff = _LL2MC[-1]
    for i, band in enumerate(_LLBAND):
        if abs_lat >= band:
            coeff = _LL2MC[i]
            break
    # 百度 LL2MC：x = c0 + c1*|lng|；y = 多项式(|lat| / c9)
    x = coeff[0] + coeff[1] * abs_lng
    y = _poly_lat(abs_lat / coeff[9], coeff)
    if lng < 0:
        x = -x
    if lat < 0:
        y = -y
    return x, y


def bd09mc_to_bd09ll(x: float, y: float) -> tuple[float, float]:
    """百度墨卡托米坐标 → 百度经纬度（BD09LL），返回 (lat, lng)。

    百度分享落地页内嵌 JSON 的 `"point":{"x":..,"y":..}` 即为 BD09MC 坐标。
    """
    abs_x = abs(x)
    abs_y = abs(y)
    coeff = _MC2LL[-1]
    for i, band in enumerate(_MCBAND):
        if abs_y >= band:
            coeff = _MC2LL[i]
            break
    # 百度 MC2LL：lng = c0 + c1*|x|；lat = 多项式(|y| / c9)
    lng = coeff[0] + coeff[1] * abs_x
    lat = _poly_lat(abs_y / coeff[9], coeff)
    if x < 0:
        lng = -lng
    if y < 0:
        lat = -lat
    return lat, lng


def convert(lat: float, lng: float, src: str, dst: str) -> tuple[float, float]:
    """任意两坐标系互转，返回 (lat, lng)，保留 6 位小数。

    src/dst ∈ {"gcj02", "bd09", "wgs84", "bd09mc"}（bd09mc 仅作为源或目标扩展）。
    """
    src = (src or "").lower()
    dst = (dst or "").lower()
    valid = {"gcj02", "bd09", "wgs84", "bd09mc"}
    if src not in valid:
        raise ValueError(f"不支持的源坐标系: {src!r}")
    if dst not in valid:
        raise ValueError(f"不支持的目标坐标系: {dst!r}")
    if src == dst:
        return round(float(lat), 6), round(float(lng), 6)

    # 先统一转换到 GCJ-02
    if src == "wgs84":
        glat, glng = wgs84_to_gcj02(lat, lng)
    elif src == "bd09":
        glat, glng = bd09_to_gcj02(lat, lng)
    elif src == "bd09mc":
        glat, glng = bd09_to_gcj02(*bd09mc_to_bd09ll(lat, lng))
    else:
        glat, glng = lat, lng

    # 再从 GCJ-02 转到目标
    if dst == "gcj02":
        out_lat, out_lng = glat, glng
    elif dst == "wgs84":
        out_lat, out_lng = gcj02_to_wgs84(glat, glng)
    elif dst == "bd09":
        out_lat, out_lng = gcj02_to_bd09(glat, glng)
    else:  # bd09mc
        blat, blng = gcj02_to_bd09(glat, glng)
        return bd09ll_to_bd09mc(blat, blng)
    return round(out_lat, 6), round(out_lng, 6)
