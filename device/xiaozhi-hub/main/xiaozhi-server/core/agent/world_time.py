"""「纽约现在几点」「东京和我们差几个小时」：按系统时区表直接算，不交给大模型（冬令时、夏令时它常差一小时）。

2026-12-23 Claude r108。只认常见城市和国家的整句问法；句子里还有别的事就返回 None，照旧交给大模型。
地名用 thinksmart_tz 的城市表（后台选时区也是那一份），世界时钟页面有、它没有的补在 _MORE。
"""

from __future__ import annotations

from datetime import datetime
import re
from zoneinfo import ZoneInfo

_MORE = {
    "Asia/Shanghai": "中国 国内 青岛 大连 厦门 三亚", "Asia/Taipei": "台湾", "Asia/Hong_Kong": "澳门", "Asia/Jakarta": "印尼 巴厘岛",
    "Asia/Tokyo": "福冈 北海道 冲绳", "Asia/Yangon": "仰光 缅甸", "Asia/Dhaka": "达卡 孟加拉国 孟加拉", "Asia/Kathmandu": "加德满都 尼泊尔",
    "Asia/Colombo": "科伦坡 斯里兰卡", "Asia/Karachi": "卡拉奇 巴基斯坦", "Asia/Tashkent": "塔什干 乌兹别克斯坦", "Asia/Ulaanbaatar": "乌兰巴托 蒙古",
    "Asia/Tehran": "德黑兰 伊朗", "Asia/Riyadh": "沙特", "Asia/Dubai": "阿联酋", "Asia/Kolkata": "新德里 孟买 加尔各答",
    "Europe/Budapest": "布达佩斯 匈牙利", "Europe/Bucharest": "布加勒斯特 罗马尼亚", "Europe/Kyiv": "基辅 乌克兰", "Atlantic/Reykjavik": "雷克雅未克 冰岛",
    "Europe/Moscow": "圣彼得堡", "Europe/Rome": "佛罗伦萨", "Europe/Berlin": "科隆 斯图加特",
    "America/Los_Angeles": "拉斯维加斯 圣迭戈 加州", "America/New_York": "底特律", "America/Bogota": "波哥大 哥伦比亚", "America/Lima": "利马 秘鲁",
    "America/Sao_Paulo": "里约热内卢", "Africa/Nairobi": "内罗毕 肯尼亚", "Africa/Lagos": "拉各斯 尼日利亚", "Africa/Casablanca": "卡萨布兰卡 摩洛哥",
}
# 一个国家好几个时区：说两头；俄罗斯、巴西、墨西哥、印度尼西亚说首都（最大城市）
_WIDE = {
    "美国": (("美国东部", "America/New_York"), ("西部", "America/Los_Angeles")),
    "加拿大": (("多伦多", "America/Toronto"), ("温哥华", "America/Vancouver")),
    "澳大利亚": (("悉尼", "Australia/Sydney"), ("珀斯", "Australia/Perth")),
    "澳洲": (("悉尼", "Australia/Sydney"), ("珀斯", "Australia/Perth")),
    "俄罗斯": (("莫斯科", "Europe/Moscow"),),
    "巴西": (("圣保罗", "America/Sao_Paulo"),),
    "墨西哥": (("墨西哥城", "America/Mexico_City"),),
    "印度尼西亚": (("雅加达", "Asia/Jakarta"),),
}
# 智利和美国都有圣地亚哥，问的是哪个说不准；新疆官方用北京时间，时区表里写的是当地习惯的「新疆时间」
_SKIP = frozenset({"圣地亚哥", "维多利亚", "协调世界时", "全球标准", "零时区", "安大略", "新疆", "乌鲁木齐", "中国新疆"})
_CJK = re.compile(r"[一-鿿]{2,}")
_state: dict = {}


def _places() -> dict[str, tuple[tuple[str, str], ...]]:
    if "places" in _state:
        return _state["places"]
    out: dict[str, tuple[tuple[str, str], ...]] = dict(_WIDE)
    rows = []
    try:
        from core.agent import fast_time

        if fast_time._tz_mod is not None:
            rows = list(fast_time._tz_mod.CURATED_TIMEZONES)
    except Exception:
        rows = []
    for tz, zh, _en, country, words in rows:
        for name in _CJK.findall(f"{zh} {words} {country}"):
            if name not in _SKIP:
                out.setdefault(name, ((name, tz),))
    for tz, words in _MORE.items():
        for name in words.split():
            out.setdefault(name, ((name, tz),))
    _state["places"] = out
    return out


_NOW = r"(?:现在|当前|此刻|目前|这个时候|这时候|这个点)?"
_THERE = r"(?:那边|那儿|那里|那头|当地)?"
_CLOCK = r"(?:几点钟?|几点几分|几点多|什么时间|啥时间|什么时候|多少点)(?:了)?"
_LIGHT = r"(?:白天|晚上|早上|上午|下午|半夜|夜里|黑夜|凌晨|黑天)"
_DAY = r"(?:几月几[号日]|几[号日]|星期几|周几|礼拜几)(?:了)?"
_HERE = r"(?P<here>我们这边|我们这里|我们这儿|咱们这边|咱们这里|我们|咱们|这边|这里|这儿|本地|北京|上海|中国|国内)(?:这边|这里)?"
_MANY = r"(?:多少|几)个?(?:小时|钟头)?"


def _rules():
    if "rules" not in _state:
        names = "|".join(sorted((re.escape(n) for n in _places()), key=len, reverse=True))
        p = rf"(?:{names})?(?P<p>{names})"
        q = rf"(?:{names})?(?P<q>{names})"
        _state["rules"] = tuple((flag, re.compile(rx)) for flag, rx in (
            ("", rf"{_NOW}{p}{_THERE}(?:的)?(?:时间)?{_NOW}(?:的)?(?:时间)?(?:是|到)?{_CLOCK}"),
            ("", rf"{_NOW}(?:的)?{p}{_THERE}{_NOW}(?:的)?时间(?:是多少)?"),
            ("", rf"{_NOW}{p}{_THERE}{_NOW}(?:是)?{_LIGHT}还是{_LIGHT}"),
            ("d", rf"(?:今天|现在)?{p}{_THERE}(?:今天|现在)?(?:是)?{_DAY}"),
            ("", rf"{p}{_THERE}(?:和|跟|与|同|离)?{_HERE}(?:的)?(?:时差)?(?:有|是)?(?:相?差)?{_MANY}(?:的?时差)?"),
            ("", rf"{_HERE}(?:和|跟|与|同|离){q}{_THERE}(?:的)?(?:时差)?(?:有|是)?(?:相?差)?{_MANY}(?:的?时差)?"),
            ("", rf"{p}{_THERE}比{_HERE}(?:快|慢|早|晚){_MANY}"),
            ("", rf"{_HERE}比{q}{_THERE}(?:快|慢|早|晚){_MANY}"),
            ("", rf"{p}{_THERE}(?:的)?(?:时差)(?:是|有)?{_MANY}"),
        ))
    return _state["rules"]


def match(core: str, utc8: bool) -> str | None:
    """整句就是在问某个地方现在几点、几号、差几个小时，返回分类名；别的返回 None。"""
    for flag, rx in _rules():
        m = rx.fullmatch(core)
        if not m:
            continue
        d = m.groupdict()
        if d.get("here") in ("北京", "上海", "中国", "国内") and not utc8:
            return None      # 大屏在外地时，「和北京差几个小时」问的不是和大屏的时差
        return f"world_time:{d.get('p') or d.get('q')}{'|d' if flag else ''}"
    return None


def _gap(mins: int) -> str:
    h, m = divmod(abs(mins), 60)
    if not h:
        return "半小时" if m == 30 else f"{m}分钟"
    n = "两" if h == 2 else str(h)
    if m == 30:
        return f"{n}个半小时"
    return f"{h}小时{m}分钟" if m else f"{n}个小时"


def reply(kind: str, now: datetime) -> str | None:
    from core.agent.fast_time import _WEEKDAYS, format_spoken_time

    place, _, flag = kind.removeprefix("world_time:").partition("|")
    here = now if now.tzinfo is not None else now.astimezone()
    parts = []
    for name, tz in _places().get(place) or ():
        try:
            there = here.astimezone(ZoneInfo(tz))
        except (KeyError, ValueError, OSError):
            return None
        days = (there.date() - here.date()).days
        when = f"{there.month}月{there.day}日，{_WEEKDAYS[there.weekday()]}，" if flag else {2: "后天", 1: "明天", -1: "昨天", -2: "前天"}.get(days, "")
        diff = int((there.utcoffset() - here.utcoffset()).total_seconds() // 60)
        how = "和这边时间一样" if not diff else f"{'' if parts else '比这边'}{'快' if diff > 0 else '慢'}{_gap(diff)}"
        parts.append(f"{name}{'' if parts else '现在'}是{when}{format_spoken_time(there)}，{how}")
    return "；".join(parts) or None
