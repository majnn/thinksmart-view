"""查天气：天气和空气质量用 Open-Meteo，地名用 OpenStreetMap 的 Nominatim 换成经纬度（查不到再试 Open-Meteo 自带的地名查询）。
都免费、不用 Key。原来用和风天气：项目共用的 Key 已经失效（2026-11 起返回 401），天气数据还是抓网页解析的，已舍弃。

没说地点时查「本地」：后台设置的所在地 > 宽带公网 IP 定位的城市 > 配置里的 default_location。
"""

from __future__ import annotations
import asyncio
import json
import math
import os
import re
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx
from config.logger import setup_logging
from plugins_func.register import register_function, ToolType, ActionResponse, Action
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from core.connection import ConnectionHandler

TAG = __name__
logger = setup_logging()

NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
OM_GEO_URL = "https://geocoding-api.open-meteo.com/v1/search"
FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
AIR_URL = "https://air-quality-api.open-meteo.com/v1/air-quality"
# Nominatim 的使用规定：要带能认出应用的 User-Agent，每秒最多 1 次，结果要缓存
USER_AGENT = "thinksmart-view weather plugin/1.0"
TIMEOUT = httpx.Timeout(8.0, connect=4.0)  # 设备上实测每个接口 1.5 秒左右
NOMINATIM_INTERVAL = 1.1
DEFAULT_LOCATION = "广州"
FORECAST_DAYS = 7
REPORT_TTL = 3600  # 天气缓存 1 小时
PLACE_MISS_TTL = 600  # 查不到的地名 10 分钟内不再查
WEEKDAYS = "一二三四五六日"

GET_WEATHER_FUNCTION_DESC = {
    "type": "function",
    "function": {
        "name": "get_weather",
        "description": "查天气：现在的天气、未来 7 天预报、接下来 12 小时会不会下雨下雪、空气质量、气象预警。用户没说地点时不传 location，查本地。",
        "parameters": {
            "type": "object",
            "properties": {
                "location": {
                    "type": "string",
                    "description": "地点，城市或区县，例如 杭州、深圳南山区、东京；用户说的是省份就传省会城市（广东→广州），景点请换成它所在的区县或城市。查本地天气时不传",
                },
            },
            "required": [],
        },
    },
}

# WMO 天气代码 https://open-meteo.com/en/docs
WMO = {
    0: "晴", 1: "晴间多云", 2: "多云", 3: "阴",
    45: "雾", 48: "雾凇",
    51: "毛毛雨", 53: "毛毛雨", 55: "毛毛雨", 56: "冻毛毛雨", 57: "冻毛毛雨",
    61: "小雨", 63: "中雨", 65: "大雨", 66: "冻雨", 67: "冻雨",
    71: "小雪", 73: "中雪", 75: "大雪", 77: "米雪",
    80: "阵雨", 81: "阵雨", 82: "强阵雨", 85: "阵雪", 86: "大阵雪",
    95: "雷阵雨", 96: "雷阵雨伴有冰雹", 99: "雷阵雨伴有冰雹",
}
RAIN_CODES = set(range(51, 68)) | {80, 81, 82}
SNOW_CODES = {71, 73, 75, 77, 85, 86}
WIND_DIRS = ["北", "东北", "东", "东南", "南", "西南", "西", "西北"]
# 风速（km/h）上限 → 风力等级
BEAUFORT = [1, 6, 12, 20, 29, 39, 50, 62, 75, 89, 103, 118]
# PM2.5（μg/m³，24 小时）分级，HJ 633
PM25_LEVELS = [(35, "优"), (75, "良"), (115, "轻度污染"), (150, "中度污染"), (250, "重度污染")]


class WeatherError(Exception):
    """查天气失败，message 可以直接告诉用户。"""


@dataclass(frozen=True)
class Place:
    name: str  # 念给用户听的名字，例如 天河区（广州市）
    lat: float
    lon: float


# ---------- 地名 ----------

import contextlib
import ssl
import threading
import weakref

_places = {}  # 地名 -> (时间, Place 或 None)
_nominatim_locks: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock]" = weakref.WeakKeyDictionary()
_nominatim_last = 0.0
_ORIG_ASYNC_CLIENT = httpx.AsyncClient
_HTTP_CLIENTS: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, httpx.AsyncClient]" = weakref.WeakKeyDictionary()
_SSL_LOCK = threading.Lock()
_SHARED_SSL_CTX = None


def _get_ssl_ctx():
    global _SHARED_SSL_CTX
    if _SHARED_SSL_CTX is None:
        with _SSL_LOCK:
            if _SHARED_SSL_CTX is None:
                _SHARED_SSL_CTX = ssl.create_default_context()
    return _SHARED_SSL_CTX


def _get_nominatim_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lk = _nominatim_locks.get(loop)
    if lk is None:
        lk = asyncio.Lock()
        _nominatim_locks[loop] = lk
    return lk


def _client():
    if httpx.AsyncClient is not _ORIG_ASYNC_CLIENT:
        return httpx.AsyncClient(timeout=TIMEOUT, headers={"User-Agent": USER_AGENT})
    loop = asyncio.get_running_loop()
    c = _HTTP_CLIENTS.get(loop)
    if c is None or c.is_closed:
        c = _HTTP_CLIENTS[loop] = httpx.AsyncClient(
            timeout=TIMEOUT,
            headers={"User-Agent": USER_AGENT},
            verify=_get_ssl_ctx(),
            limits=httpx.Limits(max_connections=8, max_keepalive_connections=4),
        )
    return contextlib.nullcontext(c)


async def _nominatim(name: str):
    global _nominatim_last
    async with _get_nominatim_lock():
        wait = _nominatim_last + NOMINATIM_INTERVAL - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        try:
            async with _client() as client:
                # featureType=settlement：只在城市、区县、乡镇这些居民点和行政区里找。不加的话模糊匹配太宽，
                # 「杭州西湖区」会查成一所大学、乱说的地名会查成某家餐馆
                resp = await client.get(NOMINATIM_URL, params={
                    "q": name, "format": "jsonv2", "limit": 1, "accept-language": "zh-CN",
                    "featureType": "settlement"})
        finally:
            _nominatim_last = time.monotonic()
    resp.raise_for_status()
    items = resp.json()
    if not isinstance(items, list) or not items or not isinstance(items[0], dict):
        return None
    item = items[0]
    lat_f, lon_f = float(item["lat"]), float(item["lon"])
    if not (math.isfinite(lat_f) and math.isfinite(lon_f)):
        return None
    # display_name 例如「天河区, 广州市, 广东省, 中国」；国外的会带几种写法，例如「纽约;紐約, 纽约州;紐約州, 美国;美國」「东京都/東京都, 日本」
    parts = [p.split(";")[0].split("/")[0].strip() for p in str(item.get("display_name") or name).split(",")]
    return Place(_label(parts) or name, lat_f, lon_f)


def _label(parts) -> str:
    """念给用户听的地名：本身 +（省市区），例如「南山街道（广东省深圳市南山区）」。只写上一级会分不清同名的
    （深圳和鹤岗都有南山区）。去掉邮编和最后的国家名。"""
    parts = [p for p in parts if p and not p.isdigit()]
    if not parts:
        return ""
    upper = list(reversed(parts[1:-1]))  # 中间是上级行政区，最后一个是国家
    return parts[0] + (f"（{''.join(upper)}）" if upper else "")


_GEO_CITY_SUFFIXES = ("特别行政区", "自治州", "自治县", "新区", "市", "区", "县", "盟", "旗")
_GEO_SKIP_FEATURES = frozenset({"AIRP", "AIRF", "AIRH", "RSTN", "HTL", "MALL", "PK"})


def _strip_cn_geo_suffix(name: str) -> str:
    s = (name or "").strip()
    for suf in _GEO_CITY_SUFFIXES:
        if s.endswith(suf) and len(s) - len(suf) >= 2:
            return s[:-len(suf)]
    return s


async def _open_meteo_geo(name: str):
    """Open-Meteo 的地名查询只认得大城市，而且不认「市」「区」「新区」等后缀；优先居民点按人口挑最大的那个。"""
    cands = list(dict.fromkeys(x for x in (name, _strip_cn_geo_suffix(name)) if x))
    async with _client() as client:
        for q in cands:
            resp = await client.get(OM_GEO_URL, params={"name": q, "count": 10, "language": "zh", "format": "json"})
            resp.raise_for_status()
            payload = resp.json()
            if not isinstance(payload, dict):
                continue
            results = []
            for r in payload.get("results") or []:
                if not isinstance(r, dict) or not r.get("name"):
                    continue
                try:
                    lat_f, lon_f = float(r["latitude"]), float(r["longitude"])
                except (KeyError, TypeError, ValueError):
                    continue
                if math.isfinite(lat_f) and math.isfinite(lon_f):
                    results.append(r)
            if results:
                settlements = [r for r in results if str(r.get("feature_code") or "").upper() not in _GEO_SKIP_FEATURES]
                pool = settlements or results
                r = max(pool, key=lambda r: r.get("population") or 0)
                admin = r.get("admin1")
                label = r["name"] + (f"（{admin}）" if admin and admin != r["name"] else "")
                return Place(label, float(r["latitude"]), float(r["longitude"]))
    return None


async def find_place(name: str) -> Place:
    name = (name or "").strip()[:64]
    if not name:
        raise WeatherError("请告诉我具体的城市名称")
    cached = _places.get(name)
    if cached and (cached[1] is not None or time.time() - cached[0] < PLACE_MISS_TTL):
        if cached[1] is None:
            raise WeatherError(f"没找到「{name}」这个地方")
        return cached[1]
    place, failed, any_ok = None, None, False
    for lookup in (_nominatim, _open_meteo_geo):
        try:
            place = await lookup(name)
            any_ok = True
        except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError) as e:
            failed = e
            logger.bind(tag=TAG).warning(f"查地名「{name}」失败（{lookup.__name__}）: {e!r}")
            continue
        if place:
            break
    if place is None and failed is not None and not any_ok:
        raise WeatherError("地名查询服务连不上")
    if len(_places) >= 256:
        now_ts = time.time()
        for k, v in list(_places.items()):
            if v[1] is None and now_ts - v[0] >= PLACE_MISS_TTL:
                _places.pop(k, None)
        while len(_places) >= 256:
            _places.pop(next(iter(_places)), None)
    _places[name] = (time.time(), place)
    if place is None:
        raise WeatherError(f"没找到「{name}」这个地方")
    return place


# ---------- 天气 ----------

_reports = {}  # 经纬度 -> (时间, 报告)


def _num(value, digits=0):
    if value is None or isinstance(value, bool):
        return "?"
    try:
        fv = float(value)
    except (TypeError, ValueError):
        return "?"
    if not math.isfinite(fv):
        return "?"
    if digits:
        rv = round(fv, digits)
        return f"{0.0 if rv == 0 else rv:.{digits}f}"
    iv = int(round(fv))
    return f"{0 if iv == 0 else iv}"


def _wind(speed_kmh, degrees) -> str:
    if speed_kmh is None or isinstance(speed_kmh, bool):
        return ""
    try:
        sp = float(speed_kmh)
    except (TypeError, ValueError):
        return ""
    if not math.isfinite(sp):
        return ""
    sp = max(0.0, sp)
    level = next((i for i, top in enumerate(BEAUFORT) if sp < top), 12)
    if level == 0:
        return "无风"
    deg_f = None
    if degrees is not None and not isinstance(degrees, bool):
        try:
            cand = float(degrees)
            if math.isfinite(cand):
                deg_f = cand
        except (TypeError, ValueError):
            deg_f = None
    direction = WIND_DIRS[round(deg_f / 45) % 8] + "风" if deg_f is not None else "风"
    return f"{direction} {level} 级"


def _day_weather(code, rain_mm) -> str:
    """一天的天气：Open-Meteo 的日代码取一天里最严重的天气，零点几毫米的毛毛雨也会报成雨（和和风对比过），
    雨量不到 1 毫米说成「多云，可能有零星小雨」。"""
    text = WMO.get(code, "未知")
    if code in RAIN_CODES and (rain_mm or 0) < 1.0:
        return "多云，可能有零星小雨"
    if code in (51, 53, 55):
        return "小雨"
    return text


def _pm25_level(pm25) -> str:
    return next((name for top, name in PM25_LEVELS if pm25 <= top), "严重污染")


def _day_label(day: date, today: date) -> str:
    names = {0: "今天", 1: "明天", 2: "后天"}
    prefix = names.get((day - today).days, "")
    return f"{prefix}{day.month}月{day.day}日 周{WEEKDAYS[day.weekday()]}"


def _rain_next_hours(hourly: dict, now: datetime, hours=12) -> str:
    """接下来 12 小时哪几个钟头可能下雨或下雪（概率 ≥ 50% 或降水 ≥ 0.3 毫米）。"""
    wet, known = [], False
    times = hourly.get("time") or []
    probs = hourly.get("precipitation_probability") or []
    mms = hourly.get("precipitation") or []
    codes = hourly.get("weather_code") or []
    for i, t in enumerate(times):
        prob = probs[i] if i < len(probs) else 0
        mm = mms[i] if i < len(mms) else 0
        code = codes[i] if i < len(codes) else None
        try:
            start = datetime.fromisoformat(str(t).replace("Z", "+00:00"))
        except (ValueError, TypeError):
            continue
        if start.tzinfo is not None and now.tzinfo is None:
            start = start.replace(tzinfo=None)
        elif start.tzinfo is None and now.tzinfo is not None:
            start = start.replace(tzinfo=now.tzinfo)
        if start + timedelta(hours=1) <= now or start > now + timedelta(hours=hours):
            continue
        known = known or prob is not None or mm is not None
        if (prob or 0) >= 50 or (mm or 0) >= 0.3:
            wet.append((start, prob or 0, code))
    if not wet:      # 2026-12-23 Claude r108：没有逐小时数据时不说「基本不会下雨」
        return f"接下来 {hours} 小时：基本不会下雨" if known else ""
    what = "下雪" if any(code in SNOW_CODES for _, _, code in wet) else "下雨"

    def clock(t):
        return ("" if t.date() == now.date() else "明天") + f"{t.hour} 点"

    first, last = wet[0][0], wet[-1][0] + timedelta(hours=1)
    top = max(p for _, p, _ in wet)
    span = clock(first) if len(wet) == 1 else f"{clock(first)}到{clock(last)}"
    return f"接下来 {hours} 小时：{span}可能{what}，降水概率最高 {top}%"


def format_report(place: Place, forecast: dict, air: dict = None) -> str:
    cur = forecast.get("current") or {}
    daily = forecast.get("daily") or {}
    now = datetime.fromisoformat(cur["time"]) if cur.get("time") else datetime.now()
    lines = [f"地点：{place.name}"]
    wind = _wind(cur.get("wind_speed_10m"), cur.get("wind_direction_10m"))
    lines.append(
        f"现在（{now:%H:%M}）：{WMO.get(cur.get('weather_code'), '未知')}，{_num(cur.get('temperature_2m'))}°C，"
        f"体感 {_num(cur.get('apparent_temperature'))}°C，湿度 {_num(cur.get('relative_humidity_2m'))}%"
        + (f"，{wind}" if wind else "")
    )
    pm25 = ((air or {}).get("current") or {}).get("pm2_5")
    if pm25 is not None:
        lines.append(f"空气质量：{_pm25_level(pm25)}（PM2.5 {_num(pm25)}）")
    rain = _rain_next_hours(forecast.get("hourly") or {}, now)
    if rain:
        lines.append(rain)
    today = now.date()

    def column(name, i):
        values = daily.get(name) or []
        return values[i] if i < len(values) else None

    for i, day in enumerate(daily.get("time", [])):
        d = date.fromisoformat(day)
        weather = _day_weather(column("weather_code", i), column("precipitation_sum", i))
        prob = column("precipitation_probability_max", i)
        lines.append(
            f"{_day_label(d, today)}：{weather}，{_num(column('temperature_2m_min', i))}～"
            f"{_num(column('temperature_2m_max', i))}°C" + (f"，降水概率 {prob}%" if prob is not None else "")
        )
    return "\n".join(lines)


def _place_day(utc_off) -> date | None:
    """那个地方现在是哪一天（utc_off 秒）；不知道时差就不判断。"""
    return None if utc_off is None else (datetime.fromtimestamp(time.time(), timezone.utc) + timedelta(seconds=utc_off)).date()


async def fetch_report(place: Place) -> str:
    key = f"{place.lat:.2f},{place.lon:.2f}"
    cached = _reports.get(key)
    if cached and time.time() - cached[0] < REPORT_TTL and _place_day(cached[2]) == cached[3]:
        return cached[1]      # 当地过了零点就重新查，不然「今天」还是昨天
    common = {"latitude": place.lat, "longitude": place.lon, "timezone": "auto"}
    try:
        async with _client() as client:
            forecast_req = client.get(FORECAST_URL, params={
                **common, "forecast_days": FORECAST_DAYS,
                "current": "temperature_2m,relative_humidity_2m,apparent_temperature,weather_code,"
                           "wind_speed_10m,wind_direction_10m",
                "hourly": "precipitation_probability,precipitation,weather_code",
                "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_sum,"
                         "precipitation_probability_max",
            })
            air_req = client.get(AIR_URL, params={**common, "current": "pm2_5"})
            forecast_resp, air_resp = await asyncio.gather(forecast_req, air_req, return_exceptions=True)
        if isinstance(forecast_resp, Exception):
            raise forecast_resp
        forecast_resp.raise_for_status()
        forecast = forecast_resp.json()
        if not isinstance(forecast, dict) or forecast.get("error") is True:
            raise ValueError("open-meteo returned error payload")
        air = None
        if isinstance(air_resp, httpx.Response) and air_resp.status_code == 200:
            raw_air = air_resp.json()
            if isinstance(raw_air, dict) and raw_air.get("error") is not True:
                air = raw_air
        else:
            logger.bind(tag=TAG).warning(f"空气质量没查到: {air_resp!r}")
        report = format_report(place, forecast, air)
    except (httpx.HTTPError, ValueError, KeyError, TypeError, IndexError) as e:
        logger.bind(tag=TAG).error(f"查天气失败（{place.name}）: {e!r}")
        raise WeatherError("天气服务暂时连不上")
    if len(_reports) >= 256:
        now_ts = time.time()
        for k, v in list(_reports.items()):
            if now_ts - v[0] >= REPORT_TTL:
                _reports.pop(k, None)
        while len(_reports) >= 256:
            _reports.pop(next(iter(_reports)), None)
    off = forecast.get("utc_offset_seconds")
    off = off if isinstance(off, (int, float)) and not isinstance(off, bool) and abs(off) <= 86400 else None
    _reports[key] = (time.time(), report, off, _place_day(off))
    return report


HOME_WEATHER_BASE = "http://127.0.0.1:8095"
_HOME_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _fetch_home_json_sync(base_url: str, path: str, timeout_s: float = 1.6):
    req = urllib.request.Request(
        f"{base_url.rstrip('/')}{path}",
        headers={"Host": "127.0.0.1:8095", "Accept": "application/json"},
        method="GET",
    )
    try:
        with _HOME_NO_PROXY_OPENER.open(req, timeout=timeout_s) as r:
            if r.status == 200:
                data = json.loads(r.read(262144).decode("utf-8", errors="replace"))
                return data if isinstance(data, dict) else None
    except Exception:
        return None
    return None


def _format_home_weather_report(data: dict) -> str:
    """将 ThinkSmart 主页同源天气数据格式化为语音播报文本，确保大屏显示与语音播报 100% 一致。"""
    city = str(data.get("city") or "本地").strip()
    now_w = data.get("now") or {}
    air = data.get("air") or {}
    daily = data.get("daily") if isinstance(data.get("daily"), list) else []
    hourly = data.get("hourly") if isinstance(data.get("hourly"), list) else []
    city_tz = None   # 2026-12-12 Claude：外地城市按它自己的时区说「现在」「今天」（多伦多晚上 7 点时，北京已经是明天早上）
    with contextlib.suppress(Exception):
        tz_name = str(data.get("tz") or "").strip()
        if tz_name:
            city_tz = ZoneInfo(tz_name)
    try:
        now_dt = datetime.fromtimestamp(float(data["updated"]), tz=city_tz) if data.get("updated") else datetime.now(city_tz)
    except (TypeError, ValueError, OSError):
        now_dt = datetime.now(city_tz)
    real_now = datetime.now(city_tz) if city_tz is not None else datetime.now()
    age_min = max(0, int(time.time() - now_dt.timestamp()) // 60) if data.get("updated") else 0

    def _val_or_q(v) -> str:
        if v is None:
            return "?"
        s = str(v).strip()
        return s if s else "?"

    lines = [f"地点：{city}（主页同源实况）"]
    # 2026-12-23 Claude r108：有气象预警先说预警（原来语音从来不提）；同时过滤已过期的预警
    now_wall = time.time()
    alerts = [
        a for a in (data.get("alerts") if isinstance(data.get("alerts"), list) else [])
        if isinstance(a, dict)
        and not a.get("lifted")
        and "解除" not in str(a.get("title") or "")
        and not (isinstance(a.get("ends"), (int, float)) and not isinstance(a.get("ends"), bool) and a["ends"] > 0 and a["ends"] <= now_wall)
    ]
    if alerts:
        def _short(a) -> str:
            return str(a.get("short") or a.get("title") or "气象预警").strip()[:30]
        body = re.sub(r"\s+", "", str(alerts[0].get("text") or ""))
        others = "、".join(dict.fromkeys(_short(a) for a in alerts[1:4]))
        lines.append(f"气象预警（正在生效，要提醒用户）：{_short(alerts[0])}" + (f"，另有{others}" if others else "")
                     + (f"。预警内容：{body[:120]}{'…' if len(body) > 120 else ''}" if body else ""))
    cond = str(now_w.get("text") or "未知").strip()
    temp = _val_or_q(now_w.get("temp"))
    feels = now_w.get("feels") if now_w.get("feels") not in (None, "") else now_w.get("feels_like")
    hum = now_w.get("humidity")
    w_dir = str(now_w.get("wind_dir") or "").strip()
    w_sc = str(now_w.get("wind_scale") or "").strip()
    if w_sc == "0" or w_dir == "无风":
        wind_s = "无风"
    elif w_dir and w_sc:
        wind_s = f"{w_dir} {w_sc} 级"
    elif w_sc:
        wind_s = f"{w_sc} 级风"
    else:
        wind_s = w_dir

    if age_min >= 60:      # 天气服务连不上时主页拿上次的数据顶着：要说清楚是什么时候的
        ago = f"{age_min // 60} 小时前" if age_min < 1440 else f"{age_min // 1440} 天前"
        cur_parts = [f"最近一次实况（{ago}，{now_dt.month}月{now_dt.day}日 {now_dt:%H:%M}，之后一直没更新上）：{cond}，{temp}°C"]
    else:
        cur_parts = [f"现在（{now_dt:%H:%M}）：{cond}，{temp}°C"]
    if feels not in (None, ""):
        cur_parts.append(f"体感 {feels}°C")
    if hum not in (None, ""):
        cur_parts.append(f"湿度 {hum}%")
    if wind_s:
        cur_parts.append(wind_s)
    lines.append("，".join(cur_parts))

    if isinstance(air, dict) and (air.get("category") or air.get("aqi")):
        cat = str(air.get("category") or "").strip()
        aqi_v = str(air.get("aqi") or "").strip()
        pm25_v = ""
        for p in (air.get("pollutants") or []):
            if isinstance(p, dict) and str(p.get("name") or "").upper() in ("PM2.5", "PM2_5") and p.get("value") not in (None, "", "--"):
                pm25_v = str(p["value"])
                break
        extra = "，".join(x for x in (f"AQI {aqi_v}" if aqi_v else "", f"PM2.5 {pm25_v}" if pm25_v else "") if x)
        lines.append(f"空气质量：{cat or '实时'}" + (f"（{extra}）" if extra else ""))

    today = real_now.date()      # 「今天」按现在算，不按数据是哪天取的；已经过去的日子不报
    ahead = [d for d in daily if isinstance(d, dict) and str(d.get("date") or "9") >= today.isoformat()]
    if ahead:
        daily = ahead
    if daily and isinstance(daily[0], dict) and daily[0].get("sunrise") and daily[0].get("sunset"):
        lines.append(f"日出 {daily[0]['sunrise']}，日落 {daily[0]['sunset']}")

    if hourly:
        now_ts = time.time()
        fresh_h = []
        for h in hourly:
            if not isinstance(h, dict):
                continue
            hts = h.get("ts")
            if isinstance(hts, (int, float)) and not isinstance(hts, bool) and math.isfinite(hts):
                if hts <= now_ts - 3600:
                    continue
            elif age_min >= 180:
                continue
            fresh_h.append(h)
        wet, fresh_h = [], fresh_h[:12]
        for h in fresh_h:
            try:
                pf = float(h.get("pop") or 0)
                pop = int(pf) if math.isfinite(pf) else 0
            except (TypeError, ValueError, OverflowError):
                pop = 0
            htxt = str(h.get("text") or "")
            if pop >= 45 or any(k in htxt for k in ("雨", "雪", "雹")):
                wet.append((str(h.get("time") or ""), pop, htxt))
        if not fresh_h:
            pass                 # 逐小时预报全是过去的钟点：不拿它说接下来
        elif not wet:
            lines.append(f"接下来 {len(fresh_h)} 小时：基本不会下雨")
        else:
            what = "下雪" if any("雪" in x[2] for x in wet) else "下雨"
            top_pop = max(x[1] for x in wet)
            span = wet[0][0] if len(wet) == 1 else f"{wet[0][0]}到{wet[-1][0]}"
            lines.append(f"接下来 {len(fresh_h)} 小时：{span}可能{what}" + (f"，降水概率最高 {top_pop}%" if top_pop > 0 else ""))

    for d in daily[:FORECAST_DAYS]:
        if not isinstance(d, dict) or not d.get("date"):
            continue
        try:
            dd = date.fromisoformat(str(d["date"]))
            lbl = _day_label(dd, today)
        except ValueError:
            lbl = str(d["date"])
        d_txt = str(d.get("text") or "未知")
        n_txt = str(d.get("text_night") or "")
        wx = f"{d_txt}转{n_txt}" if (n_txt and n_txt != d_txt) else d_txt
        lines.append(f"{lbl}：{wx}，{_val_or_q(d.get('min'))}～{_val_or_q(d.get('max'))}°C")
    return "\n".join(lines)


def _query_home_weather_sync(target_city: str, base_url: str) -> str | None:
    clean = str(target_city or "").strip()
    if not clean:
        det0 = _fetch_home_json_sync(base_url, "/api/home/weather/detail", timeout_s=2.8)
        if isinstance(det0, dict) and det0.get("ok") and (det0.get("daily") or det0.get("days") or det0.get("now")):
            return _format_home_weather_report(det0)
    base_w = _fetch_home_json_sync(base_url, "/api/home/weather", timeout_s=2.2)
    if not (isinstance(base_w, dict) and base_w.get("ok")):
        return None
    home_city = str(base_w.get("city") or "").strip()
    allowed = [str(c).strip() for c in (base_w.get("cities") or []) if str(c).strip()]

    def _norm(c: str) -> str:
        return c[:-1] if len(c) > 2 and c.endswith(("市", "区", "县")) else c

    matched = ""
    if not clean:
        matched = (allowed[0] if allowed else "") or home_city
    else:
        cn = _norm(clean)
        for cand in allowed:
            if clean == cand or cn == _norm(cand):
                matched = cand
                break
        if not matched and home_city and (clean == home_city or cn == _norm(home_city)):
            matched = allowed[0] if allowed else home_city
        if not matched:
            clean = cn or clean
            det_direct = _fetch_home_json_sync(
                base_url,
                "/api/home/weather/detail?" + urllib.parse.urlencode({"city": clean}),
                timeout_s=3.2,
            )
            if isinstance(det_direct, dict) and det_direct.get("ok"):
                return _format_home_weather_report(det_direct)
            return None

    if matched:
        det = _fetch_home_json_sync(
            base_url,
            "/api/home/weather/detail?" + urllib.parse.urlencode({"city": matched}),
            timeout_s=2.6,
        )
        if isinstance(det, dict) and det.get("ok"):
            return _format_home_weather_report(det)
    if not clean or (home_city and _norm(clean) == _norm(home_city)):
        return _format_home_weather_report(base_w)
    return None


async def home_weather_report(conn, location: str = None) -> str | None:
    """优先向本机 ThinkSmart 主页(:8095)读取同源气象；未命中或单元测试隔离态返回 None 交由 Open-Meteo 兜底。"""
    force_base = os.environ.get("THINKSMART_HOME_WEATHER_URL", "").strip()
    if os.environ.get("PYTEST_CURRENT_TEST") and not force_base:
        return None
    base_url = force_base or HOME_WEATHER_BASE
    explicit_loc = str(location or "").strip()
    # 没传 location 时直接读主页(:8095)当前主城市实况，确保在大屏「设置 → 天气音乐」改完主城市后语音与主页 100% 同步；
    # 仅在主页未就绪且需回退 Open-Meteo 时，local_query 才会读取 plugins.get_weather.location。
    return await asyncio.to_thread(_query_home_weather_sync, explicit_loc, base_url)


# ---------- 本地 ----------

def _ip_city(conn) -> str:
    """宽带公网 IP 所在的城市（按设备地址缓存）。"""
    from core.utils.cache.manager import cache_manager, CacheType
    from core.utils.util import get_ip_info

    ip = getattr(conn, "client_ip", None)
    if not ip:
        return ""
    info = cache_manager.get(CacheType.IP_INFO, ip)
    if info is None:
        info = get_ip_info(ip, logger)
        if info:
            cache_manager.set(CacheType.IP_INFO, ip, info)
    return ((info or {}).get("city") or "").strip()


_LOCAL_PLACEHOLDERS = frozenset({
    "本地", "当地", "本市", "当前城市", "当前位置", "所在地", "这儿", "这里", "local", "current", "here", "null", "none",
})


def local_query(conn) -> str:
    """本地查哪里：后台设置的所在地 > IP 定位的城市 > default_location。"""
    raw_cfg = getattr(conn, "config", None)
    plugins = raw_cfg.get("plugins") if isinstance(raw_cfg, dict) else {}
    cfg = plugins.get("get_weather") if isinstance(plugins, dict) else {}
    if not isinstance(cfg, dict):
        cfg = {}
    raw_loc = cfg.get("location")
    location = raw_loc.strip() if isinstance(raw_loc, str) else ""
    if location and location.lower() not in _LOCAL_PLACEHOLDERS:
        return location
    raw_wc = raw_cfg.get("weather_city") if isinstance(raw_cfg, dict) else ""
    wc = raw_wc.strip() if isinstance(raw_wc, str) else ""
    if wc and wc.lower() not in _LOCAL_PLACEHOLDERS:
        return wc
    raw_def = cfg.get("default_location")
    def_loc = raw_def.strip() if isinstance(raw_def, str) else ""
    return _ip_city(conn) or def_loc or DEFAULT_LOCATION


async def local_report(conn) -> str:
    home_rep = await home_weather_report(conn, None)
    if home_rep:
        return home_rep
    query = await asyncio.to_thread(local_query, conn)  # IP 定位是同步请求
    return await fetch_report(await find_place(query))


@register_function("get_weather", GET_WEATHER_FUNCTION_DESC, ToolType.SYSTEM_CTL)
async def get_weather(conn: "ConnectionHandler", location: str = None, lang: str = "zh_CN"):
    loc_str = location.strip() if isinstance(location, str) else ""
    if loc_str.lower() in _LOCAL_PLACEHOLDERS:
        loc_str = ""
    try:
        if loc_str:
            home_rep = await home_weather_report(conn, loc_str)
            report = home_rep if home_rep else await fetch_report(await find_place(loc_str))
        else:
            report = await local_report(conn)
    except WeatherError as e:
        return ActionResponse(Action.REQLLM, f"没查到天气：{e}。请简短告诉用户这次没查到，稍后再试。", None)
    return ActionResponse(Action.REQLLM, report, None)
