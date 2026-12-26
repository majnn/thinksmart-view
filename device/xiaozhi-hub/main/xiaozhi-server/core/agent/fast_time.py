"""纯查本机确定性状态的本地直答模块（时间/日期/农历 + 本机读数零思考直答）。

在呼名和语音清记录之后、意图识别和大模型之前拦截明确的纯查询短句：
直接读取系统时间或本机只读状态（音量/亮度/光感/主城实况/计时/闹钟/留言/在听音乐/网络/硬件状态）
并直接送 TTS 播报，绕过大模型节省延时与 Token，也不写入对话历史（conn.dialogue / chat.db），
避免污染后续多轮对话上下文。外地的时间、日期和时差由 world_time.py 直答（「纽约现在几点了」）；
复杂句、修改控制指令、外地天气、非今日日期、否定句均放行大模型。
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import json
import math
import os
from pathlib import Path
import re
import shutil
import sys
import time
from typing import TYPE_CHECKING
import urllib.request
import uuid

from core.agent import spoken_queries, world_time
from core.utils import turn_gen

for _tz_dir in ('/usr/local/bin', str(Path(__file__).resolve().parents[5] / 'system' / 'bin')):
    if os.path.isdir(_tz_dir) and _tz_dir not in sys.path:
        sys.path.append(_tz_dir)
try:
    import thinksmart_tz as _tz_mod
except Exception:
    _tz_mod = None

if TYPE_CHECKING:
    from core.connection import ConnectionHandler

TAG = __name__

TTS_WAIT_SECONDS = 3.0
LOCAL_HTTP_TIMEOUT = 0.6
WEATHER_MAX_AGE_SEC = 5400.0
_TIMESYNC_FILE = Path("/run/systemd/timesync/synchronized")
_THERMAL_ROOT = Path("/sys/class/thermal")
_MEMINFO_PATH = Path("/proc/meminfo")
_UPTIME_PATH = Path("/proc/uptime")
_DISK_PATH = Path("/")
_WEEKDAYS = ("星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日")

_LOCAL_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

_STRIP = re.compile(r"[\s，。！？、,.!?；;：:~～\"'“”‘’…·]+")
_TRAILING = re.compile(r"(?:呀|啊|呢|啦|嘛|吧|哦|哟|哈|吗|(?<![什怎这那])么)+$")
_LEADING_POLITE = re.compile(
    r"^(?:你好小智|小智小智|小智同学|小智|小麦小麦|小麦同学|小麦|哈喽小智|哈喽小麦|"
    r"请问一下|请问|麻烦你|麻烦|帮我|给我|帮忙|能不能|能|可以|"
    r"喂|嗨|哈喽|你好|您好|嗯|啊|呃|哦|那|那个|哎|诶)+"
)
_LEADING_ASK = re.compile(
    r"^(?:问一下|问下|查一下|查下|看一下|看下|看看|告诉我|跟我说|说一下|说下)+"
)

_ACTION_TIME = re.compile(
    r"^(?:报(?:一下|下|个)?(?:(?:现在|当前)?的?(?:北京时间|时间)|时)|"
    r"(?:看|看看|看一下|看下|查|查一下|查下|告诉我|跟我说|说一下|说下)"
    r"(?:一下|下)?(?:现在|当前)?(?:的)?(?:北京时间|时间))$"
)
_ACTION_ALARM = re.compile(
    r"^(?:看|看看|看一下|看下|查|查一下|查下)(?:我的)?闹钟$"
)
_ACTION_IP = re.compile(
    r"^(?:看|看看|看一下|看下|查|查一下|查下)(?:一下|下)?(?:设备|本机|机器|我的)?(?:局域网|内网)?ip(?:地址)?$"
)

# ---- Time / Date / Lunar patterns ----
_TIME_DATE_CORE = re.compile(
    r"^(?:(?:现在|当前|此刻|目前)?(?:是)?(?:几点钟?|几点几分)(?:了)?(?:今天|今日)?(?:是)?(?:几号|几日|几月几号|几月几日|星期几|周几|礼拜几)(?:了)?|"
    r"(?:今天|今日)(?:是)?(?:几号|几日|几月几号|几月几日|星期几|周几|礼拜几)(?:了)?(?:现在|当前)?(?:是)?(?:几点钟?|几点几分)(?:了)?|"
    r"(?:现在|当前)(?:的)?(?:时间和日期|日期和时间)(?:是多少)?)$"
)
_DATE_LUNAR_CORE = re.compile(
    r"^(?:(?:今天|今日|现在)(?:是)?(?:阳历|公历|新历)?(?:几号|几日|几月几号|几月几日)(?:和|跟|、)?(?:农历|阴历|旧历|老历)(?:几号|几日|几月几号|几月几日|初几|多少号?)(?:了)?|"
    r"(?:今天|今日|现在)(?:是)?(?:农历|阴历|旧历|老历)(?:几号|几日|几月几号|几月几日|初几|多少号?)(?:和|跟|、)?(?:阳历|公历|新历)?(?:几号|几日|几月几号|几月几日)(?:了)?)$"
)
_DATE_WEEKDAY_CORE = re.compile(
    r"^(?:今天|今日|现在)?(?:是)?(?:"
    r"(?:几号|几日|几月几号|几月几日|多少号)(?:是)?(?:星期几|周几|礼拜几)|"
    r"(?:星期几|周几|礼拜几)(?:是)?(?:几号|几日|几月几号|几月几日|多少号)"
    r")(?:了)?$"
)
_LUNAR_CORE = re.compile(
    r"^(?:(?:今天|今日|现在)(?:是)?(?:农历|阴历|旧历|老历)(?:的)?(?:几号|几日|几月几号|几月几日|初几|多少号|多少|日期)(?:了)?|"
    r"(?:今天|今日|现在)(?:的)?(?:农历|阴历|旧历|老历)(?:日期)?(?:是多少|是什么)?|"
    r"(?:农历|阴历|旧历|老历)(?:今天|今日)?(?:是)?(?:的)?(?:几号|几日|几月几号|几月几日|初几|多少号|多少)(?:了)?|"
    r"(?:农历|阴历|旧历|老历)(?:今天|今日)?(?:日期)?(?:是多少|是什么))$")
_DATE_YEAR_CORE = re.compile(
    r"^(?:今天|今日|现在)(?:是)?(?:哪年哪月哪日|哪年哪月哪号|几年几月几日|几年几月几号)(?:了)?$"
)
_YEAR_CORE = re.compile(r"^(?:今年|现在)(?:是)?(?:哪一年|哪年|几年|几几年)(?:了)?$")
_DATE_CORE = re.compile(
    r"^(?:(?:今天|今日|现在)(?:是)?(?:几号|几日|几月几号|几月几日|多少号|什么日期)(?:了)?|"
    r"(?:今天|今日|现在)(?:的)?日期(?:是多少|是什么)?|"
    r"(?:几号|几日|几月几号|几月几日)了)$"
)
_WEEKDAY_CORE = re.compile(
    r"^(?:(?:今天|今日|现在)(?:是)?(?:星期几|周几|礼拜几)(?:了)?|(?:星期几|周几|礼拜几)了)$"
)
_TIME_CORE = re.compile(
    r"^(?:(?:现在|当前|此刻|目前)(?:的)?(?:是)?(?:北京时间)?(?:现在)?(?:是)?(?:几点钟?|几点几分|什么时间|啥时间|时间(?:是多少)?)(?:了)?|"
    r"(?:北京时间)(?:现在)?(?:是)?(?:几点钟?|几点几分|什么时间|啥时间|时间(?:是多少)?)(?:了)?|"
    r"(?:几点钟|几点几分|什么时间|啥时间)了|几点了)$"
)

# ---- Device / Local read-only status patterns ----
_ALARM_VOLUME_CORE = re.compile(
    r"^(?:现在|当前|目前)?(?:的)?闹钟(?:的)?(?:音量|声音)(?:现在)?(?:是)?(?:多少|多大|百分之几)$"
)
_VOLUME_CORE = re.compile(
    r"^(?:现在|当前|目前)?(?:的)?(?:设备|扬声器|喇叭|系统)?(?:音量|声音)(?:现在)?(?:是)?(?:多少|多大|百分之几)$"
)
_BRIGHTNESS_CORE = re.compile(
    r"^(?:(?:现在|当前|目前)?(?:的)?(?:屏幕)?亮度(?:现在)?(?:是)?(?:多少|多亮|百分之几)|"
    r"(?:现在|当前|目前)?(?:自动亮度|自动调光)(?:开了|打开了|开启了|开着|开没开|关了没有)|"
    r"(?:现在|当前)?(?:是不是|是否|是)(?:开启了?|打开了?|开着的?)?(?:自动亮度|自动调光))$"
)
_LIGHT_LUX_CORE = re.compile(
    r"^(?:现在|当前|目前)?(?:的)?(?:环境光|光线|光照|光线传感器)(?:强度|照度|亮度|数值)?(?:是)?(?:多少|多亮|多少勒克斯)$"
)
_DEVICE_TEMP_CORE = re.compile(
    r"^(?:现在|当前)?(?:设备|机身|机器|cpu|主板|系统)(?:的)?温度(?:是)?(?:多少|高不高|几度|多少度)$"
)
_WEATHER_TEMP_CORE = re.compile(
    r"^(?:(?:(?:外面|室外|今天|今日)(?:现在|当前|目前)?|(?:现在|当前|目前))(?:的)?(?:气温|温度)(?:是)?(?:多少|几度|多少度)|"
    r"(?:(?:外面|室外|今天|今日)(?:现在|当前|目前)?|(?:现在|当前|目前))(?:是)?(?:几度|多少度))$"
)
# A bare “最高多少” can refer to the previous topic. Require a temperature cue.
_WEATHER_EXTREME_CORE = re.compile(
    r"^(?:(?:今天|今日)(?:的)?)?(最高|最低)(?:(?:气温|温度)(?:是)?(?:几度|多少度|多少)|(?:是)?(?:几度|多少度))$"
)
_WEATHER_HUMIDITY_CORE = re.compile(
    r"^(?:(?:外面|室外|今天|今日)(?:现在|当前|目前)?|(?:现在|当前|目前))?(?:的)?(?:空气)?湿度(?:是)?(?:多少|百分之几)$"
)
_WEATHER_AQI_CORE = re.compile(
    r"^(?:现在|当前|今天|今日)?(?:的)?(?:空气质量|空气指数|aqi|aqi指数)(?:怎么样|如何|是多少|多少|好不好|好)$"
)
_WEATHER_SUN_CORE = re.compile(
    r"^(?:(?:今天|今日)(?:几点|什么时候)(?:日出|日落|天黑)|"
    r"(?:现在|今天|今日)?(?:太阳)(?:几点|什么时候)(?:日出|日落|天黑|落山|出来|下山)|"
    r"(?:今天|今日)?(?:的)?(?:日出|日落|日出日落)(?:时间)?(?:是)?(?:几点|什么时候|是多少)?)$"
)
_TIMER_LEFT_CORE = re.compile(
    r"^(?:现在|当前)?(?:的)?(?:倒计时|计时器|计时)(?:还剩|还有|剩)(?:多久|多少时间|多长时间|几分钟|多少秒)$"
)
_FOCUS_LEFT_CORE = re.compile(
    r"^(?:现在|当前)?(?:的)?(?:专注计时|专注|番茄钟)(?:还剩|还有|剩)(?:多久|多少时间|多长时间|几分钟|多少秒)$"
)
_TIMER_ELAPSED_CORE = re.compile(
    r"^(倒计时|计时器|秒表)(?:已经)?(?:走了|过了|跑了)(?:多久|多少时间|多长时间)了?$"
)
_TIMER_STATUS_CORE = re.compile(r"^(?:倒计时|计时器)(?:状态|进度)(?:怎么样)?$")
_NEXT_ALARM_CORE = re.compile(
    r"^(?:(?:我)?(?:现在|当前|目前)?(?:设了|定了|设置了|有)(?:几个|多少个|哪些|什么)闹钟|"
    r"(?:下一个|最近的|最近一个)?闹钟(?:是)?(?:几点|什么时候)(?:响)?)$"
)
_DAY_ALARM_CORE = re.compile(r"^(今天|明天)(?:有|有没有|有几个|有多少个)(?:设|定)?闹钟$")
_UNREAD_MESSAGES_CORE = re.compile(
    r"^(?:(?:现在|当前)?(?:有|有没有)(?:新的?|未读)?(?:留言|消息)|(?:有)?(?:几条|多少条)(?:新的?|未读)?留言)$"
)
_NOW_PLAYING_CORE = re.compile(
    r"^(?:(?:现在|当前|正在)(?:放的|播放的|放|播放)(?:是)?(?:什么歌|哪首歌|啥歌)|"
    r"(?:这首|当前这首)(?:歌)?(?:叫什么|是什么歌|叫啥|谁唱的)|"
    r"(?:这是|这首是)(?:什么歌|啥歌|谁唱的))$"
)
_NETWORK_IP_CORE = re.compile(
    r"^(?:设备|本机|机器|我的|当前|现在)?(?:的)?(?:局域网|内网)?ip(?:地址)?(?:是)?(?:多少|什么)$"
)
_WIFI_INFO_CORE = re.compile(
    r"^(?:(?:现在|当前|设备|本机)?(?:连的|连接的|连着)(?:是)?(?:哪个|什么|啥)wifi|"
    r"(?:当前|现在)?(?:的)?wifi(?:名称|名字|叫什么|是什么|信号怎么样|信号多少|信号强不强))$"
)
_DEVICE_MEM_CORE = re.compile(
    r"^(?:(?:现在|当前)?(?:设备|本机|系统)?(?:内存|运行内存)(?:用了多少|占用多少|还剩多少|剩余多少|多少)|"
    r"(?:还有|还剩)(?:多少|多大)(?:可用)?内存)$"
)
_DEVICE_DISK_CORE = re.compile(
    r"^(?:(?:现在|当前)?(?:设备|本机|机身)?(?:磁盘|硬盘|存储|存储空间)(?:还剩多少|剩余多少|用了多少|占用多少|多少)|"
    r"(?:还有|还剩)(?:多少|多大)(?:存储|磁盘|硬盘)?空间)$"
)
_DEVICE_UPTIME_CORE = re.compile(
    r"^(?:设备|机器|本机|系统)?(?:已经)?(?:开机|连续运行|运行)(?:了)?(?:多久|多长时间)(?:了)?$"
)

_CLASSIFY_RULES = (
    ("time_date", _TIME_DATE_CORE),
    ("date_lunar", _DATE_LUNAR_CORE),
    ("date_weekday", _DATE_WEEKDAY_CORE),
    ("lunar", _LUNAR_CORE),
    ("date_year", _DATE_YEAR_CORE),
    ("year", _YEAR_CORE),
    ("date", _DATE_CORE),
    ("weekday", _WEEKDAY_CORE),
    ("time", _TIME_CORE),
    ("alarm_volume", _ALARM_VOLUME_CORE),
    ("volume", _VOLUME_CORE),
    ("brightness", _BRIGHTNESS_CORE),
    ("light_lux", _LIGHT_LUX_CORE),
    ("device_temp", _DEVICE_TEMP_CORE),
    ("weather_temp", _WEATHER_TEMP_CORE),
    ("weather_humidity", _WEATHER_HUMIDITY_CORE),
    ("weather_aqi", _WEATHER_AQI_CORE),
    ("weather_sun", _WEATHER_SUN_CORE),
    ("timer_left", _TIMER_LEFT_CORE),
    ("timer_status", _TIMER_STATUS_CORE),
    ("focus_left", _FOCUS_LEFT_CORE),
    ("next_alarm", _NEXT_ALARM_CORE),
    ("unread_messages", _UNREAD_MESSAGES_CORE),
    ("now_playing", _NOW_PLAYING_CORE),
    ("network_ip", _NETWORK_IP_CORE),
    ("wifi_info", _WIFI_INFO_CORE),
    ("device_mem", _DEVICE_MEM_CORE),
    ("device_disk", _DEVICE_DISK_CORE),
    ("device_uptime", _DEVICE_UPTIME_CORE),
)

_TIME_KINDS = frozenset({
    "time", "time_beijing", "date", "date_year", "year", "weekday",
    "date_weekday", "time_date", "lunar", "date_lunar",
})
_BEIJING_TZ = ZoneInfo("Asia/Shanghai")


def _now() -> datetime:
    if _tz_mod is not None:
        return _tz_mod.local_now()
    return datetime.now().astimezone()


def _num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _is_utc8(now: datetime) -> bool:
    aware = now if now.tzinfo is not None else now.astimezone()
    return aware.utcoffset() == timedelta(hours=8)


def _clock_ready(now: datetime) -> bool:
    if now.year < 2024:
        return False
    if _TIMESYNC_FILE.parent.exists() and not _TIMESYNC_FILE.exists():
        return False
    return True


def _unwrap_speaker_content(text: str) -> str:
    s = (text or "").lstrip()
    if s.startswith("{"):
        try:
            obj = json.loads(s)
            if isinstance(obj, dict) and isinstance(obj.get("content"), str):
                return obj["content"]
        except (ValueError, TypeError):
            pass
    return text


def _strip_leading_until_stable(text: str, *patterns: re.Pattern[str]) -> str:
    cur = text
    while cur:
        nxt = cur
        for pat in patterns:
            nxt = pat.sub("", nxt)
        if nxt == cur:
            break
        cur = nxt
    return cur


def classify(text: str, now: datetime | None = None) -> str | None:
    """判断一句话是否只是单纯问当前时间/日期/农历或本机确定性读数。"""
    t = _STRIP.sub("", text or "").lower().replace("wi-fi", "wifi")
    if not t or len(t) > 24:
        return None
    cur_now = now if now is not None else _now()
    p = _TRAILING.sub("", t)
    p = _strip_leading_until_stable(p, _LEADING_POLITE)
    if not p:
        return None

    if _ACTION_TIME.match(p):
        if "北京" in p and not _is_utc8(cur_now):
            return "time_beijing"   # 2026-12-12 Claude：设备不在东八区时直接按北京时间答（以前交给大模型，它不知道设备在哪个时区）
        return "time"
    if _ACTION_ALARM.match(p):
        return "next_alarm"
    if _ACTION_IP.match(p):
        return "network_ip"

    core = _strip_leading_until_stable(p, _LEADING_POLITE, _LEADING_ASK)
    if not core:
        return None

    kind = _classify_core(core, cur_now)
    if kind is not None:
        return kind

    # 只在原规则未命中时尝试口语变体。保留原文供播报、说话人识别和失败回退。
    spoken = spoken_queries.normalize(core)
    if spoken != core:
        kind = _classify_core(spoken, cur_now)
        if kind is not None:
            return kind
    return spoken_queries.match(spoken) or world_time.match(spoken, _is_utc8(cur_now))


def _classify_core(core: str, cur_now: datetime) -> str | None:
    if m := _WEATHER_EXTREME_CORE.match(core):
        return "weather_high" if m[1] == "最高" else "weather_low"
    if m := _DAY_ALARM_CORE.match(core):
        return "alarm_today" if m[1] == "今天" else "alarm_tomorrow"
    if m := _TIMER_ELAPSED_CORE.match(core):
        return {"倒计时": "countdown_elapsed", "计时器": "timer_elapsed", "秒表": "stopwatch_elapsed"}[m[1]]

    for kind, pattern in _CLASSIFY_RULES:
        if pattern.match(core):
            if kind == "time" and "北京" in core and not _is_utc8(cur_now):
                return "time_beijing"
            if kind == "weather_sun" and "日出日落" not in core:
                return "weather_sunrise" if "日出" in core or core.endswith("出来") else "weather_sunset"
            return kind
    return None


def format_spoken_time(now: datetime) -> str:
    """将时间格式化为适合中文 TTS 自然朗读的口语文本。"""
    h = now.hour
    m = now.minute
    if h == 0:
        period, hour_str = "凌晨", "零"
    elif 1 <= h <= 4:
        period, hour_str = "凌晨", "两" if h == 2 else str(h)
    elif 5 <= h <= 7:
        period, hour_str = "早上", str(h)
    elif 8 <= h <= 11:
        period, hour_str = "上午", str(h)
    elif h == 12:
        period, hour_str = "中午", "12"
    elif 13 <= h <= 17:
        h12 = h - 12
        period, hour_str = "下午", "两" if h12 == 2 else str(h12)
    else:
        period, hour_str = "晚上", str(h - 12)

    if m == 0:
        min_str = "整"
    elif m < 10:
        min_str = f"零{m}分"
    else:
        min_str = f"{m}分"
    return f"{period}{hour_str}点{min_str}"


def _resolve_lunar_text(now: datetime, explicit_now: bool) -> str | None:
    from core.utils import current_time

    lunar_str = ""
    if not explicit_now or now.date() == _now().date():
        lunar_str = str(current_time.get_current_lunar_date() or "").strip()
    else:
        try:
            import cnlunar

            today_lunar = cnlunar.Lunar(now.replace(tzinfo=None), godType="8char")
            lunar_str = "%s年%s%s" % (
                today_lunar.lunarYearCn,
                today_lunar.lunarMonthCn[:-1],
                today_lunar.lunarDayCn,
            )
        except Exception:
            lunar_str = ""
    if not lunar_str or lunar_str == "农历获取失败":
        return None
    return lunar_str


def build_reply(kind: str, now: datetime | None = None) -> str | None:
    """根据分类和系统时间生成口语播报内容；无法获取时返回 None 交回正常流程。"""
    explicit_now = now is not None
    cur_now = now if explicit_now else _now()
    if not _clock_ready(cur_now):
        return "系统时间还在同步中，请稍后再试"

    weekday = _WEEKDAYS[cur_now.weekday()]
    if kind == "time":
        return f"现在是{format_spoken_time(cur_now)}"
    if kind == "time_beijing":
        aware = cur_now if cur_now.tzinfo is not None else cur_now.astimezone()
        bj = aware.astimezone(_BEIJING_TZ)
        gap = (bj.date() - aware.date()).days
        day = "明天" if gap == 1 else ("昨天" if gap == -1 else "")
        return f"北京时间现在是{day}{format_spoken_time(bj)}"
    if kind in ("date", "date_weekday"):
        return f"今天是{cur_now.month}月{cur_now.day}日，{weekday}"
    if kind == "date_year":
        return f"今天是{cur_now.year}年{cur_now.month}月{cur_now.day}日，{weekday}"
    if kind == "year":
        return f"今年是{cur_now.year}年"
    if kind == "weekday":
        return f"今天是{weekday}"
    if kind == "time_date":
        return f"现在是{format_spoken_time(cur_now)}，今天是{cur_now.month}月{cur_now.day}日，{weekday}"
    if kind == "lunar":
        lunar_str = _resolve_lunar_text(cur_now, explicit_now)
        return f"今天是农历{lunar_str}" if lunar_str else None
    if kind == "date_lunar":
        lunar_str = _resolve_lunar_text(cur_now, explicit_now)
        if not lunar_str:
            return None
        return f"今天是{cur_now.month}月{cur_now.day}日，{weekday}，农历{lunar_str}"
    return None


def _fmt_temp(v) -> str | None:
    try:
        n = round(float(str(v).strip()))
    except (TypeError, ValueError, OverflowError):
        return None
    return f"零下{abs(n)}度" if n < 0 else f"{n}度"


def _day_extreme(day: dict | None, now_temp, field: str) -> str | None:
    """今天的最低（min）或最高（max）。实际已经比预报更冷、更热时按现在的气温说，
    不然会说出「现在零下16度，今天最低零下15度」。"""
    vals = []
    for v in ((day or {}).get(field), now_temp):
        try:
            f = float(str(v).strip())
        except (TypeError, ValueError):
            f = math.nan
        vals.append(f if math.isfinite(f) else None)
    edge, cur = vals
    if edge is None:
        return None
    return _fmt_temp(edge if cur is None else (min if field == "min" else max)(edge, cur))


def _fmt_hhmm(hhmm: str | None) -> str | None:
    m = re.match(r"^\s*(\d{1,2}):(\d{2})\s*$", str(hhmm or ""))
    if not m:
        return None
    h, mn = int(m.group(1)), int(m.group(2))
    if not (0 <= h < 24 and 0 <= mn < 60):
        return None
    if mn == 0:
        return f"{h}点整"
    if mn < 10:
        return f"{h}点零{mn}分"
    return f"{h}点{mn}分"


def _fmt_duration(sec) -> str:
    total = max(0, round(float(sec)))
    if total < 60:
        return f"{total}秒"
    if total < 3600:
        m, s = divmod(total, 60)
        return f"{m}分钟" if s == 0 else f"{m}分{s}秒"
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if m == 0 and s == 0:
        return f"{h}小时"
    if s == 0:
        return f"{h}小时零{m}分" if m < 10 else f"{h}小时{m}分"
    return f"{h}小时{m}分{s}秒"


def _fmt_bytes_spoken(b: int) -> str:
    mb = max(0.0, float(b)) / (1024 * 1024)
    if mb >= 1024:
        gb_str = f"{mb / 1024:.1f}".rstrip("0").rstrip(".")
        return f"{gb_str}G"
    return f"{round(mb)}兆"


def _fetch_json_sync(url: str, timeout: float = LOCAL_HTTP_TIMEOUT) -> dict | None:
    req = urllib.request.Request(url, headers={"Accept": "application/json"}, method="GET")
    try:
        with _LOCAL_OPENER.open(req, timeout=timeout) as resp:
            raw = resp.read(262144)
        data = json.loads(raw.decode("utf-8", errors="replace"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


async def _fetch_json(url: str, timeout: float = LOCAL_HTTP_TIMEOUT) -> dict | None:
    return await asyncio.to_thread(_fetch_json_sync, url, timeout)


async def _fetch_volume_reply() -> str | None:
    env = dict(os.environ)
    env.setdefault("XDG_RUNTIME_DIR", "/run/user/1000")
    try:
        proc = await asyncio.create_subprocess_exec(
            "wpctl",
            "get-volume",
            "@DEFAULT_AUDIO_SINK@",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env=env,
        )
    except OSError:
        return None
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=LOCAL_HTTP_TIMEOUT)
    except BaseException as exc:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        try:
            await proc.wait()
        except Exception:
            pass
        if isinstance(exc, asyncio.TimeoutError):
            return None
        raise
    if proc.returncode != 0:
        return None
    txt = out.decode("utf-8", errors="replace")
    m = re.search(r"Volume:\s*([\d.]+)", txt)
    if not m:
        return None
    pct = max(0, min(100, round(float(m.group(1)) * 100)))
    return f"当前音量是百分之{pct}" + ("，已静音" if "[MUTED]" in txt else "")


async def _resolve_weather_reply(kind: str, cur_now: datetime) -> str | None:
    data = await _fetch_json("http://127.0.0.1:8095/api/home/weather")
    if not data or not data.get("ok"):
        return None
    upd = data.get("updated")
    if not _num(upd):
        return None
    age = time.time() - float(upd)
    if age < -5.0 or age > WEATHER_MAX_AGE_SEC:
        return None

    city = str(data.get("city") or "本地").strip() or "本地"
    now_w = data.get("now") if isinstance(data.get("now"), dict) else {}
    daily = data.get("daily") if isinstance(data.get("daily"), list) else []
    city_now = cur_now
    city_tz = str(data.get("tz") or "").strip()
    if city_tz:
        try:
            city_now = datetime.fromtimestamp(cur_now.timestamp(), tz=ZoneInfo(city_tz))
        except (KeyError, ValueError, OverflowError, OSError):
            city_now = cur_now
    today_iso = city_now.strftime("%Y-%m-%d")
    today_d = next((d for d in daily if isinstance(d, dict) and d.get("date") == today_iso), None)
    if today_d is None and daily and isinstance(daily[0], dict) and not daily[0].get("date"):
        today_d = daily[0]

    if kind == "weather_temp":
        now_t = _fmt_temp(now_w.get("temp"))
        if not now_t:
            return None
        feels_t = _fmt_temp(now_w.get("feels"))
        parts = [f"{city}现在{now_t}"]
        if feels_t and feels_t != now_t:
            parts.append(f"体感{feels_t}")
        if today_d:
            min_t = _day_extreme(today_d, now_w.get("temp"), "min")
            max_t = _day_extreme(today_d, now_w.get("temp"), "max")
            if min_t and max_t:
                parts.append(f"今天{min_t}到{max_t}")
        return "，".join(parts)

    if kind in ("weather_high", "weather_low"):
        label, field = ("最高", "max") if kind == "weather_high" else ("最低", "min")
        temp = _day_extreme(today_d, now_w.get("temp"), field)
        return f"{city}今天{label}气温{temp}" if temp else None

    if kind == "weather_humidity":
        hum = str(now_w.get("humidity", "")).strip().rstrip("%")
        if not re.fullmatch(r"\d+(?:\.\d+)?", hum) or not 0 <= float(hum) <= 100:
            return None
        return f"{city}当前空气湿度百分之{hum}"

    if kind == "weather_aqi":
        air = data.get("air") if isinstance(data.get("air"), dict) else {}
        cat = str(air.get("category") or "").strip()
        aqi = str(air.get("aqi", "")).strip()
        if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", aqi):
            aqi = ""
        if cat and aqi:
            return f"{city}当前空气质量{cat}，空气质量指数{aqi}"
        if cat:
            return f"{city}当前空气质量{cat}"
        if aqi:
            return f"{city}当前空气质量指数{aqi}"
        return None

    if kind in ("weather_sun", "weather_sunrise", "weather_sunset"):
        if not today_d:
            return None
        sr = _fmt_hhmm(today_d.get("sunrise"))
        ss = _fmt_hhmm(today_d.get("sunset"))
        if kind == "weather_sun" and sr and ss:
            return f"{city}今天{sr}日出，{ss}日落"
        if kind == "weather_sunrise" and sr:
            return f"{city}今天{sr}日出"
        if kind == "weather_sunset" and ss:
            return f"{city}今天{ss}日落"
        return None

    return None


async def _other_timers(cur_now: datetime) -> str:
    """主页圆环之外还在走的倒计时（闹钟里的，2026-12-23 起可以同时有几个），接在后面一起报。"""
    al = await _fetch_json("http://127.0.0.1:8090/api/alarms")
    items = al.get("items") if isinstance(al, dict) and al.get("ok") and al.get("synced") is not False else None
    now_ts = cur_now.timestamp()
    rows = sorted(
        (it for it in (items if isinstance(items, list) else []) if isinstance(it, dict) and it.get("kind") == "timer"
         and _num(it.get("at")) and it["at"] >= now_ts),
        key=lambda it: it["at"],
    )
    return "".join(f"，{str(it.get('label') or '').strip() or '另一个倒计时'}还剩{_fmt_duration(it['at'] - now_ts)}" for it in rows[:3])


async def _resolve_timer_reply(kind: str, cur_now: datetime) -> str | None:
    home = await _fetch_json("http://127.0.0.1:8095/api/home/timer")
    home_ok = bool(home and home.get("ok") and "timer" in home)
    timer = home["timer"] if home_ok and isinstance(home["timer"], dict) else None
    elapsed = kind in ("timer_elapsed", "stopwatch_elapsed", "countdown_elapsed")
    if timer and timer.get("phase") in ("running", "paused", "done"):
        mode = timer.get("mode")
        phase = timer.get("phase")
        prefix = str(timer.get("label") or "").strip() or ("秒表" if mode == "stopwatch" else "倒计时")
        paused = "已暂停，" if phase == "paused" else ""
        if mode == "stopwatch" and kind in ("timer_elapsed", "stopwatch_elapsed", "timer_status"):
            return f"{prefix}{paused}已经过了{_fmt_duration(timer['elapsed'])}" if _num(timer.get("elapsed")) else None
        if mode == "countdown" and kind != "stopwatch_elapsed":
            rem = timer.get("remaining")
            if elapsed:
                total = timer.get("total")
                return f"{prefix}{paused}已经过了{_fmt_duration(total - rem)}" if _num(rem) and _num(total) else None
            if phase == "done":
                return f"{prefix}已经到点了" + await _other_timers(cur_now)
            return f"{prefix}{paused}还剩{_fmt_duration(rem)}" + await _other_timers(cur_now) if _num(rem) else None

    if kind == "stopwatch_elapsed":
        return "当前没有运行中的秒表" if home_ok else None
    if elapsed:
        return None  # 小智倒计时的公开列表只提供响铃时间，无法得出已走时间。

    al = await _fetch_json("http://127.0.0.1:8090/api/alarms")
    if not al or not al.get("ok") or al.get("synced") is False or not isinstance(al.get("items"), list):
        return None
    now_ts = cur_now.timestamp()
    rows = sorted(
        (it for it in al["items"] if isinstance(it, dict) and it.get("kind") == "timer"
         and _num(it.get("at")) and it["at"] >= now_ts),
        key=lambda it: it["at"],
    )
    if rows:
        return "，".join(f"{str(it.get('label') or '').strip() or '倒计时'}还剩{_fmt_duration(it['at'] - now_ts)}" for it in rows[:4])
    return "当前没有运行中的计时器" if home_ok else None


async def _resolve_focus_reply() -> str | None:
    data = await _fetch_json("http://127.0.0.1:8093/api/study")
    focus = data.get("focus") if data else None
    if not isinstance(focus, dict):
        return None
    if focus.get("phase") is None:
        return "当前没有运行中的专注计时"
    if focus["phase"] not in ("focus", "break") or not _num(focus.get("remaining")):
        return None
    label = "专注" if focus["phase"] == "focus" else "休息"
    return f"{label}还剩{_fmt_duration(focus['remaining'])}"


async def _resolve_next_alarm_reply(cur_now: datetime, day: str | None = None) -> str | None:
    data = await _fetch_json(f"http://127.0.0.1:8090/api/alarms?day={day or 'all'}")
    if not data or not data.get("ok") or data.get("synced") is False or not isinstance(data.get("items"), list):
        return None
    items = [
        it for it in data["items"]
        if isinstance(it, dict) and it.get("kind") == "alarm"
    ]
    day_label = {"today": "今天", "tomorrow": "明天"}.get(day, "当前")
    if not items:
        return f"{day_label}没有{'待响的' if day else '设置'}闹钟"

    def _sort_key(it):
        return float(it["at"]) if _num(it.get("at")) else float("inf")

    items.sort(key=_sort_key)
    nxt = items[0]
    n = len(items)
    lbl = str(nxt.get("label") or "").strip()
    when_desc = ""
    if _num(nxt.get("at")):
        try:
            dt = datetime.fromtimestamp(nxt["at"], tz=cur_now.tzinfo)
        except (OverflowError, OSError, ValueError):
            return None
        day_diff = (dt.date() - cur_now.date()).days
        day_prefix = "今天" if day_diff == 0 else ("明天" if day_diff == 1 else f"{dt.month}月{dt.day}日")
        when_desc = f"{day_prefix}{format_spoken_time(dt)}"
    elif nxt.get("when"):
        when_desc = str(nxt["when"]).strip()

    head = f"{day_label}有{n}个待响的闹钟" if day else f"当前设置了{n}个闹钟"
    tail = f"，最近一个是{when_desc}" if when_desc else ""
    if lbl:
        tail += f"，内容是{lbl}"
    return head + tail


async def _resolve_now_playing_reply() -> str | None:
    data = await _fetch_json("http://127.0.0.1:8091/api/music/status?omit_heavy=1")
    if not data:
        return None
    track = data.get("track") if isinstance(data.get("track"), dict) else {}
    title = str(track.get("title") or "").strip()
    artist = str(track.get("artist") or "").strip()
    if data.get("playing") and title:
        return f"当前正在播放{artist}的{title}" if artist else f"当前正在播放{title}"
    if data.get("paused") and title:
        return f"音乐当前已暂停，上一首是{artist}的{title}" if artist else f"音乐当前已暂停，上一首是{title}"
    return "当前没有在播放音乐"


def _read_device_temp_sync() -> str | None:
    cpu_temps: list[float] = []
    all_temps: list[float] = []
    try:
        zones = sorted(_THERMAL_ROOT.glob("thermal_zone*"))
    except OSError:
        return None
    for z in zones:
        try:
            raw_t = (z / "temp").read_text(encoding="utf-8").strip()
            val = float(raw_t)
            if val >= 200.0:
                val /= 1000.0
            if not (5.0 <= val <= 125.0):
                continue
            z_type = ""
            try:
                z_type = (z / "type").read_text(encoding="utf-8").strip().lower()
            except OSError:
                pass
            all_temps.append(val)
            if "cpu" in z_type:
                cpu_temps.append(val)
        except (OSError, ValueError):
            continue
    pool = cpu_temps or all_temps
    if not pool:
        return None
    return f"当前设备CPU温度约{round(max(pool))}度"


def _read_device_mem_sync() -> str | None:
    try:
        lines = _MEMINFO_PATH.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    total_kb = avail_kb = free_kb = None
    for ln in lines:
        if ln.startswith("MemTotal:"):
            parts = ln.split()
            if len(parts) >= 2 and parts[1].isdigit():
                total_kb = int(parts[1])
        elif ln.startswith("MemAvailable:"):
            parts = ln.split()
            if len(parts) >= 2 and parts[1].isdigit():
                avail_kb = int(parts[1])
        elif ln.startswith("MemFree:"):
            parts = ln.split()
            if len(parts) >= 2 and parts[1].isdigit():
                free_kb = int(parts[1])
    if avail_kb is None:
        avail_kb = free_kb
    if not total_kb or avail_kb is None:
        return None
    used_kb = max(0, total_kb - avail_kb)
    return f"当前内存已用{_fmt_bytes_spoken(used_kb * 1024)}，还剩约{_fmt_bytes_spoken(avail_kb * 1024)}"


def _read_device_disk_sync() -> str | None:
    try:
        u = shutil.disk_usage(str(_DISK_PATH))
    except OSError:
        return None
    return f"本机存储总计{_fmt_bytes_spoken(u.total)}，已用{_fmt_bytes_spoken(u.used)}，还剩约{_fmt_bytes_spoken(u.free)}"


def _read_device_uptime_sync() -> str | None:
    try:
        raw = _UPTIME_PATH.read_text(encoding="utf-8").split()[0]
        sec = float(raw)
    except (OSError, IndexError, ValueError):
        return None
    total = max(0, int(sec))
    if total < 60:
        return "设备已经连续运行不到1分钟"
    if total < 3600:
        return f"设备已经连续运行{total // 60}分钟"
    if total < 86400:
        h, m = divmod(total // 60, 60)
        return f"设备已经连续运行{h}小时" if m == 0 else f"设备已经连续运行{h}小时{m}分钟"
    d, rem = divmod(total, 86400)
    h, m = divmod(rem // 60, 60)
    if h == 0 and m == 0:
        return f"设备已经连续运行{d}天"
    if m == 0:
        return f"设备已经连续运行{d}天{h}小时"
    return f"设备已经连续运行{d}天{h}小时{m}分钟"


async def resolve_reply(kind: str, now: datetime | None = None) -> str | None:
    """异步生成直答文本（覆盖时间日期农历与本机只读状态）；失败或数据不可信时返回 None。"""
    cur_now = now if now is not None else _now()
    if kind in _TIME_KINDS:
        return build_reply(kind, now=now)
    if kind.startswith("world_time:"):      # 2026-12-23 Claude r108：外地几点按系统时区表算，不交给大模型
        return world_time.reply(kind, cur_now) if _clock_ready(cur_now) else "系统时间还在同步中，请稍后再试"
    if kind == "volume":
        return await _fetch_volume_reply()
    if kind == "alarm_volume":
        data = await _fetch_json("http://127.0.0.1:8090/api/alarms")
        v = data.get("volume") if data and data.get("ok") else None
        return f"当前闹钟音量是百分之{round(float(v))}" if _num(v) else None
    if kind == "brightness":
        data = await _fetch_json("http://127.0.0.1:8090/api/display")
        lvl = data.get("level") if data else None
        if not _num(lvl):
            return None
        mode = "已开启自动亮度" if data.get("auto") else "目前是手动调光"
        return f"当前屏幕亮度是百分之{round(float(lvl))}，{mode}"
    if kind == "light_lux":
        data = await _fetch_json("http://127.0.0.1:8090/api/display")
        if not data or not data.get("sensor_ok") or not _num(data.get("lux")) or float(data["lux"]) < 0:
            return None
        lux = float(data["lux"])
        lux_str = str(round(lux)) if lux >= 10 else f"{lux:.1f}".rstrip("0").rstrip(".")
        return f"当前环境光照度约{lux_str}勒克斯"
    if kind.startswith("weather_"):
        return await _resolve_weather_reply(kind, cur_now)
    if kind in ("timer_left", "timer_status", "timer_elapsed", "countdown_elapsed", "stopwatch_elapsed"):
        return await _resolve_timer_reply(kind, cur_now)
    if kind == "focus_left":
        return await _resolve_focus_reply()
    if kind in ("alarm_today", "alarm_tomorrow"):
        return await _resolve_next_alarm_reply(cur_now, day=kind.removeprefix("alarm_"))
    if kind == "next_alarm":
        return await _resolve_next_alarm_reply(cur_now)
    if kind == "unread_messages":
        data = await _fetch_json("http://127.0.0.1:8095/api/home/state")
        msgs = data.get("messages") if isinstance(data, dict) else None
        if not isinstance(msgs, dict) or not _num(msgs.get("unread")):
            return None
        n = int(msgs["unread"])
        return "当前没有未读留言" if n <= 0 else f"当前有{n}条未读留言"
    if kind == "now_playing":
        return await _resolve_now_playing_reply()
    if kind == "network_ip":
        data = await _fetch_json("http://127.0.0.1:8090/api/network")
        if not data:
            return None
        ip = str(data.get("ip") or "").strip()
        if not ip:
            return "当前还没有获取到局域网IP"
        return f"设备当前局域网IP是{ip.replace('.', '点')}"
    if kind == "wifi_info":
        data = await _fetch_json("http://127.0.0.1:8090/api/wifi")
        if not data:
            return None
        ssid = str(data.get("ssid") or "").strip()
        if not ssid:
            return "当前未连接Wi-Fi" if data.get("ok") else None
        sig = data.get("signal")
        tail = f"，信号强度百分之{round(float(sig))}" if _num(sig) else ""
        return f"当前连接的Wi-Fi是{ssid}{tail}"
    if kind == "device_temp":
        return await asyncio.to_thread(_read_device_temp_sync)
    if kind == "device_mem":
        return await asyncio.to_thread(_read_device_mem_sync)
    if kind == "device_disk":
        return await asyncio.to_thread(_read_device_disk_sync)
    if kind == "device_uptime":
        return await asyncio.to_thread(_read_device_uptime_sync)
    return None


async def _speak(conn: "ConnectionHandler", heard: str, reply: str, gen: int):
    """不经过大模型、不写入对话历史，直接送 TTS 播报。"""
    from core.handle.sendAudioHandle import send_stt_message
    from core.providers.tts.dto.dto import ContentType, SentenceType, TTSMessageDTO
    is_closing = getattr(conn, "_is_closing", None)
    deadline = asyncio.get_running_loop().time() + TTS_WAIT_SECONDS
    while not getattr(conn, "tts", None) and asyncio.get_running_loop().time() < deadline:
        if turn_gen.stale(conn, gen) or (callable(is_closing) and is_closing()):
            return "aborted"
        await asyncio.sleep(0.1)
    if turn_gen.stale(conn, gen) or (callable(is_closing) and is_closing()):
        return "aborted"
    if not getattr(conn, "tts", None):
        return False

    sid = str(uuid.uuid4().hex)
    conn.sentence_id = sid
    turn_gen.bind(conn, sid, gen)
    conn.client_abort = False
    await send_stt_message(conn, heard, gen=gen)
    if (
        getattr(conn, "client_abort", False)
        or getattr(conn, "sentence_id", None) != sid
        or turn_gen.stale(conn, gen)
    ):
        return "aborted"

    conn.tts.store_tts_text(sid, reply)
    conn.tts.tts_text_queue.put(
        TTSMessageDTO(
            sentence_id=sid,
            sentence_type=SentenceType.FIRST,
            content_type=ContentType.ACTION,
        )
    )
    conn.tts.tts_one_sentence(conn, ContentType.TEXT, content_detail=reply, sentence_id=sid)
    conn.tts.tts_text_queue.put(
        TTSMessageDTO(
            sentence_id=sid,
            sentence_type=SentenceType.LAST,
            content_type=ContentType.ACTION,
        )
    )
    return True


async def handle(conn: "ConnectionHandler", text: str, *, gen: int | None = None):
    """返回 None 表示已在本地完成直答或已中止；否则返回原文字继续走大模型流程。"""
    if gen is None:
        gen = turn_gen.current(conn)
    if turn_gen.stale(conn, gen):
        return None
    plain = _unwrap_speaker_content(text)
    if plain.lstrip().startswith("{"):
        return text
    now = _now()
    kind = classify(plain, now=now)
    if kind is None:
        return text
    reply = await resolve_reply(kind, now=now)
    if turn_gen.stale(conn, gen):
        return None
    if not reply:
        return text

    res = await _speak(conn, plain, reply, gen)
    if res is True:
        conn.logger.bind(tag=TAG).info(f"本地直答[{kind}]，跳过大模型")
        return None
    if res == "aborted":
        return None
    conn.logger.bind(tag=TAG).warning(f"本地直答[{kind}]时 TTS 尚未就绪，回退正常流程")
    return text
