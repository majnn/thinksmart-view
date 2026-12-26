"""Shared live system timezone & global IANA timezone lookup helpers for ThinkSmart View.

Single source of truth backed by `/etc/localtime` (and `/etc/timezone`, or `$TZ` when set
explicitly in isolated tests) with cheap `lstat`-based hot reloading so services pick up
`timedatectl set-timezone` changes without needing hardcoded `Asia/Shanghai` constants.
"""
from __future__ import annotations

import contextlib
import datetime
import os
from pathlib import Path
import re
import stat
import threading
import time
from typing import TypedDict
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones


class TimezoneInfo(TypedDict):
    timezone: str
    label: str
    en: str
    country: str
    offset: str
    offset_minutes: int
    abbr: str
    dst: bool
    china_holiday: bool
    local_time: str
    local_iso: str


class TimezoneEntry(TypedDict):
    timezone: str
    name: str
    en: str
    country: str
    offset: str
    offset_minutes: int
    dst: bool
    local_time: str
    sub: str

DEFAULT_TZ = 'Asia/Shanghai'
LOCALTIME_PATH = Path('/etc/localtime')
TIMEZONE_PATH = Path('/etc/timezone')
_DEFAULT_LOCALTIME_PATH = LOCALTIME_PATH
_DEFAULT_TIMEZONE_PATH = TIMEZONE_PATH

_RE_IANA_TZ = re.compile(r'^[A-Za-z][A-Za-z0-9_+-]{0,24}(?:/[A-Za-z0-9_+-]{1,32}){0,2}$')
_CHINA_TIMEZONES = frozenset({
    'Asia/Shanghai',
    'Asia/Chongqing',
    'Asia/Harbin',
    'Asia/Urumqi',
    'Asia/Kashgar',
    'Asia/Beijing',
    'PRC',
})

_NON_ZONE_PREFIXES = ('posix/', 'right/', 'SystemV/')
try:
    VALID_TIMEZONES = frozenset(
        tz for tz in available_timezones()
        if tz and tz != 'localtime' and not tz.startswith(_NON_ZONE_PREFIXES)
    )
except Exception:
    VALID_TIMEZONES = frozenset()
# 2026-12-12 Claude：系统里拿得到完整时区表时只认表里的正式名字（posix/…、right/…、localtime 这些
# 文件也能被 ZoneInfo 打开，但 timedatectl 不认，读回来还会被当成「不是中国时区」）
_FULL_LIST = len(VALID_TIMEZONES) > 100
if not VALID_TIMEZONES:
    VALID_TIMEZONES = frozenset({DEFAULT_TZ, 'UTC', 'America/Toronto'})

# (tz, zh_name, en_name, country_zh, keywords)
CURATED_TIMEZONES: tuple[tuple[str, str, str, str, str], ...] = (
    ('Asia/Shanghai', '北京 / 上海', 'Beijing / Shanghai', '中国', 'beijing shanghai zhongguo bj sh china shenzhen guangzhou hangzhou chengdu chongqing wuhan nanjing xian suzhou tianjin 深圳 广州 杭州 成都 重庆 武汉 南京 西安 天津 苏州'),
    ('Asia/Hong_Kong', '香港', 'Hong Kong', '中国香港', 'xianggang hk hongkong 澳门 aomen macau'),
    ('Asia/Taipei', '台北', 'Taipei', '中国台湾', 'taibei tw taiwan 高雄 gaoxiong 台中 taizhong'),
    ('Asia/Urumqi', '乌鲁木齐', 'Urumqi', '中国新疆', 'wulumuqi xinjiang 新疆'),
    ('Asia/Tokyo', '东京', 'Tokyo', '日本', 'dongjing riben jp japan osaka kyoto yokohama nagoya sapporo 大阪 京都 横滨 名古屋 札幌'),
    ('Asia/Seoul', '首尔', 'Seoul', '韩国', 'shouer hanguo kr korea busan incheon 釜山 仁川'),
    ('Asia/Singapore', '新加坡', 'Singapore', '新加坡', 'xinjiapo sg'),
    ('Asia/Bangkok', '曼谷', 'Bangkok', '泰国', 'mangu taiguo th thailand phuket chiangmai 普吉 清迈'),
    ('Asia/Kuala_Lumpur', '吉隆坡', 'Kuala Lumpur', '马来西亚', 'jilongpo malaixiya my malaysia penang 槟城'),
    ('Asia/Jakarta', '雅加达', 'Jakarta', '印度尼西亚', 'yajiada yinni id indonesia'),
    ('Asia/Manila', '马尼拉', 'Manila', '菲律宾', 'manila feilvbin ph philippines'),
    ('Asia/Ho_Chi_Minh', '胡志明市', 'Ho Chi Minh', '越南', 'huzhiming yuenan vn vietnam hanoi 河内'),
    ('Asia/Kolkata', '新德里 / 孟买', 'New Delhi / Mumbai', '印度', 'xindeli mengmai yindu in india bangalore 班加罗尔'),
    ('Asia/Dubai', '迪拜', 'Dubai', '阿联酋', 'dibai alianqiu ae uae abu dhabi 阿布扎比'),
    ('Asia/Riyadh', '利雅得', 'Riyadh', '沙特阿拉伯', 'liyade shate sa saudi'),
    ('Asia/Qatar', '多哈', 'Doha', '卡塔尔', 'duoha kataer qa'),
    ('Asia/Jerusalem', '耶路撒冷', 'Jerusalem', '以色列', 'yelusaleng yiselie il israel tel aviv 特拉维夫'),
    ('Asia/Almaty', '阿拉木图', 'Almaty', '哈萨克斯坦', 'alamutu hasakesitan kz'),
    ('America/Toronto', '多伦多', 'Toronto', '加拿大', 'duolunduo jianada ca canada ontario montreal ottawa 安大略 蒙特利尔 渥太华'),
    ('America/Vancouver', '温哥华', 'Vancouver', '加拿大', 'wengehua jianada ca canada bc british columbia 卑诗 维多利亚'),
    ('America/Edmonton', '卡尔加里 / 埃德蒙顿', 'Calgary / Edmonton', '加拿大', 'kaerjiali aidemengdun jianada ca canada alberta 阿尔伯塔'),
    ('America/Winnipeg', '温尼伯', 'Winnipeg', '加拿大', 'wennibo jianada ca canada manitoba'),
    ('America/Halifax', '哈利法克斯', 'Halifax', '加拿大', 'halifakesi jianada ca canada nova scotia'),
    ('America/St_Johns', '圣约翰斯', "St. John's", '加拿大', 'shengyuehansi jianada ca canada newfoundland 纽芬兰'),
    ('America/New_York', '纽约', 'New York', '美国', 'niuyue meiguo us usa nyc washington boston miami philadelphia atlanta 华盛顿 波士顿 迈阿密 费城 亚特兰大 美东'),
    ('America/Chicago', '芝加哥', 'Chicago', '美国', 'zhijiage meiguo us usa houston dallas austin 休斯顿 达拉斯 奥斯汀 美中'),
    ('America/Denver', '丹佛', 'Denver', '美国', 'danfo meiguo us usa salt lake city 盐湖城'),
    ('America/Phoenix', '菲尼克斯 / 凤凰城', 'Phoenix', '美国', 'feinikesi fenghuangcheng meiguo us usa arizona 亚利桑那'),
    ('America/Los_Angeles', '洛杉矶 / 旧金山', 'Los Angeles / San Francisco', '美国', 'luoshanji jiujinshan meiguo us usa la san francisco seattle san jose san diego 西雅图 硅谷 圣何塞 美西'),
    ('America/Anchorage', '安克雷奇', 'Anchorage', '美国', 'ankeleiqi alasijia us alaska 阿拉斯加'),
    ('Pacific/Honolulu', '火奴鲁鲁 / 檀香山', 'Honolulu', '美国', 'huonululu tanxiangshan xiaweiyi us hawaii 夏威夷'),
    ('America/Mexico_City', '墨西哥城', 'Mexico City', '墨西哥', 'moxige mx mexico'),
    ('America/Sao_Paulo', '圣保罗', 'Sao Paulo', '巴西', 'shengbaoluo baxi br brazil rio 里约'),
    ('America/Argentina/Buenos_Aires', '布宜诺斯艾利斯', 'Buenos Aires', '阿根廷', 'buyinuosiailisi agenting ar argentina'),
    ('America/Santiago', '圣地亚哥', 'Santiago', '智利', 'shengdiyage zhili cl chile'),
    ('Europe/London', '伦敦', 'London', '英国', 'lundun yingguo uk gb england scotland manchester edinburgh cambridge oxford 曼彻斯特 爱丁堡 剑桥 牛津'),
    ('Europe/Paris', '巴黎', 'Paris', '法国', 'bali faguo fr france lyon marseille nice 里昂 马赛 尼斯'),
    ('Europe/Berlin', '柏林', 'Berlin', '德国', 'bolin deguo de germany frankfurt munich hamburg 法兰克福 慕尼黑 汉堡'),
    ('Europe/Zurich', '苏黎世', 'Zurich', '瑞士', 'sulishi ruishi ch switzerland geneva 日内瓦'),
    ('Europe/Amsterdam', '阿姆斯特丹', 'Amsterdam', '荷兰', 'amusitedan helan nl netherlands rotterdam 鹿特丹'),
    ('Europe/Brussels', '布鲁塞尔', 'Brussels', '比利时', 'bulusaier bilishi be belgium'),
    ('Europe/Vienna', '维也纳', 'Vienna', '奥地利', 'weiyena aodili at austria'),
    ('Europe/Rome', '罗马', 'Rome', '意大利', 'luoma yidali it italy milan venice 米兰 威尼斯'),
    ('Europe/Madrid', '马德里', 'Madrid', '西班牙', 'madeli xibanya es spain barcelona 巴塞罗那'),
    ('Europe/Lisbon', '里斯本', 'Lisbon', '葡萄牙', 'lisiben putaoya pt portugal'),
    ('Europe/Dublin', '都柏林', 'Dublin', '爱尔兰', 'dubolin aierlan ie ireland'),
    ('Europe/Stockholm', '斯德哥尔摩', 'Stockholm', '瑞典', 'sidegeermo ruidian se sweden'),
    ('Europe/Oslo', '奥斯陆', 'Oslo', '挪威', 'aosilu nuowei no norway'),
    ('Europe/Copenhagen', '哥本哈根', 'Copenhagen', '丹麦', 'gebenhagen danmai dk denmark'),
    ('Europe/Helsinki', '赫尔辛基', 'Helsinki', '芬兰', 'heerxinji fenlan fi finland'),
    ('Europe/Warsaw', '华沙', 'Warsaw', '波兰', 'huasha bolan pl poland'),
    ('Europe/Prague', '布拉格', 'Prague', '捷克', 'bulage jieke cz czech'),
    ('Europe/Athens', '雅典', 'Athens', '希腊', 'yadian xila gr greece'),
    ('Europe/Moscow', '莫斯科', 'Moscow', '俄罗斯', 'mosike eluosi ru russia'),
    ('Europe/Istanbul', '伊斯坦布尔', 'Istanbul', '土耳其', 'yisitanbuer tuerqi tr turkey'),
    ('Australia/Sydney', '悉尼', 'Sydney', '澳大利亚', 'xini aodaliya au australia canberra 堪培拉'),
    ('Australia/Melbourne', '墨尔本', 'Melbourne', '澳大利亚', 'moerben aodaliya au australia'),
    ('Australia/Brisbane', '布里斯班', 'Brisbane', '澳大利亚', 'bulisiban aodaliya au australia'),
    ('Australia/Perth', '珀斯', 'Perth', '澳大利亚', 'posi aodaliya au australia'),
    ('Pacific/Auckland', '奥克兰', 'Auckland', '新西兰', 'aokelan xinxilan nz new zealand wellington 惠灵顿'),
    ('Africa/Cairo', '开罗', 'Cairo', '埃及', 'kailuo aiji eg egypt'),
    ('Africa/Johannesburg', '约翰内斯堡', 'Johannesburg', '南非', 'yuehanneisibao nanfei za south africa cape town 开普敦'),
    ('UTC', '协调世界时 (UTC)', 'Coordinated Universal Time', '全球标准', 'utc gmt 格林威治 零时区'),
)

# 主要城市快捷列表（网页后台下拉默认显示，其他城市/时差通过搜索获取）
MAJOR_TIMEZONES: tuple[str, ...] = (
    'Asia/Shanghai',
    'Asia/Hong_Kong',
    'Asia/Taipei',
    'Asia/Tokyo',
    'Asia/Seoul',
    'Asia/Singapore',
    'Asia/Dubai',
    'Europe/London',
    'Europe/Paris',
    'Europe/Berlin',
    'America/New_York',
    'America/Los_Angeles',
    'America/Toronto',
    'America/Vancouver',
    'Australia/Sydney',
    'UTC',
)


def _load_zone_links(path: str = '/usr/share/zoneinfo/tzdata.zi') -> dict[str, str]:
    """旧名 → 正式名（Asia/Calcutta → Asia/Kolkata），搜索结果里只放正式名。"""
    links: dict[str, str] = {}
    with contextlib.suppress(OSError, UnicodeDecodeError):
        with open(path, 'r', encoding='utf-8') as f:
            for line in f:
                if line.startswith('L '):
                    parts = line.split()
                    if len(parts) >= 3:
                        links[parts[2]] = parts[1]
    return links


ZONE_LINKS = _load_zone_links()


def canonical_timezone(name: str) -> str:
    seen = 0
    while name in ZONE_LINKS and seen < 4:
        name = ZONE_LINKS[name]
        seen += 1
    return name


_CURATED_MAP: dict[str, tuple[str, str, str, str, str]] = {
    row[0]: row for row in CURATED_TIMEZONES
}

_LOCK = threading.Lock()
_ZONE_CACHE: dict[str, ZoneInfo] = {}
_SYS_CACHE = {
    'key': None,
    'checked_mono': 0.0,
    'tz_name': DEFAULT_TZ,
    'tzset_name': None,
}


def is_valid_timezone(name: object) -> bool:
    if not isinstance(name, str):
        return False
    s = name.strip()
    if not s or len(s) > 64 or '..' in s or not _RE_IANA_TZ.fullmatch(s):
        return False
    if s == 'localtime' or s.startswith(_NON_ZONE_PREFIXES):
        return False
    if s in VALID_TIMEZONES:
        return True
    real = canonical_timezone(s)
    if real != s and real in VALID_TIMEZONES:
        return True   # 旧名（Asia/Calcutta）：Ubuntu 24.04 没装 tzdata-legacy 就没有这个文件，用的时候换成正式名
    if _FULL_LIST:
        return False
    try:
        ZoneInfo(s)
        return True
    except (ZoneInfoNotFoundError, KeyError, ValueError, OSError):
        return False


def _zoneinfo_for(name: str) -> ZoneInfo:
    z = _ZONE_CACHE.get(name)
    if z is None:
        try:
            z = ZoneInfo(name)
        except (ZoneInfoNotFoundError, KeyError, ValueError):
            try:
                z = ZoneInfo(canonical_timezone(name))
            except (ZoneInfoNotFoundError, KeyError, ValueError):
                z = ZoneInfo(DEFAULT_TZ)
        if len(_ZONE_CACHE) < 128:
            _ZONE_CACHE[name] = z
    return z


def _path_sig(p: Path):
    try:
        st = os.lstat(p)
        return (st.st_ino, st.st_mtime_ns, st.st_size, stat.S_ISLNK(st.st_mode))
    except OSError:
        return None


def _zone_tail(path_s: str) -> str:
    idx = path_s.rfind('/zoneinfo/')
    if idx < 0:
        return ''
    cand = path_s[idx + len('/zoneinfo/'):].strip().lstrip('/')
    for pre in ('posix/', 'right/'):
        if cand.startswith(pre):
            cand = cand[len(pre):]
    return cand


def _read_tz_from_files(lt_path: Path, tz_path: Path) -> str:
    # 1. `/etc/localtime` symlink -> `.../zoneinfo/America/Toronto`
    with contextlib.suppress(OSError):
        cand = _zone_tail(os.readlink(lt_path))
        if cand and is_valid_timezone(cand):
            return cand
    # 2. `/etc/timezone` text file
    with contextlib.suppress(OSError, UnicodeDecodeError):
        st = os.lstat(tz_path)
        if stat.S_ISREG(st.st_mode) and not stat.S_ISLNK(st.st_mode) and st.st_size <= 256:
            with open(tz_path, 'r', encoding='utf-8', errors='ignore') as f:
                first = f.readline(128).strip()
            if is_valid_timezone(first):
                return first
    # 3. Resolved `/etc/localtime` path fallback (for nested/relative symlinks)
    with contextlib.suppress(OSError):
        cand = _zone_tail(str(lt_path.resolve()))
        if cand and is_valid_timezone(cand):
            return cand
    return DEFAULT_TZ


def invalidate_cache() -> None:
    """Forget the cached zone name: the next read looks at /etc/localtime again (call it right after a switch,
    the 1-second shortcut could still answer with the old zone)."""
    with _LOCK:
        _SYS_CACHE['key'] = None
        _SYS_CACHE['checked_mono'] = 0.0


def read_system_timezone_name(fresh: bool = False) -> str:
    if fresh:
        invalidate_cache()
    env_tz = (os.environ.get('TZ') or '').strip()
    if env_tz.startswith(':'):
        env_tz = env_tz[1:].strip()
    if env_tz and is_valid_timezone(env_tz):
        return env_tz

    lt_path = LOCALTIME_PATH
    tz_path = TIMEZONE_PATH
    is_default = (lt_path == _DEFAULT_LOCALTIME_PATH and tz_path == _DEFAULT_TIMEZONE_PATH)
    now_m = time.monotonic()

    with _LOCK:
        if is_default and _SYS_CACHE['key'] is not None and (now_m - _SYS_CACHE['checked_mono']) < 1.0:
            return _SYS_CACHE['tz_name']
        key = (str(lt_path), str(tz_path), _path_sig(lt_path), _path_sig(tz_path))
        if _SYS_CACHE['key'] == key:
            _SYS_CACHE['checked_mono'] = now_m
            return _SYS_CACHE['tz_name']

    name = _read_tz_from_files(lt_path, tz_path)
    with _LOCK:
        _SYS_CACHE['key'] = key
        _SYS_CACHE['checked_mono'] = now_m
        _SYS_CACHE['tz_name'] = name
    return name


def get_local_tz() -> ZoneInfo:
    name = read_system_timezone_name()
    z = _zoneinfo_for(name)
    if not (os.environ.get('TZ') or '').strip():
        with _LOCK:
            if _SYS_CACHE['tzset_name'] != name:
                _SYS_CACHE['tzset_name'] = name
                if hasattr(time, 'tzset'):
                    with contextlib.suppress(Exception):
                        time.tzset()
    return z


_FOLLOW = {'thread': None}


def _follow_step(last):
    """One look: tzset() when /etc/localtime (or /etc/timezone) is not the file seen last time."""
    sig = (_path_sig(LOCALTIME_PATH), _path_sig(TIMEZONE_PATH))
    if sig != last:
        time.tzset()
        invalidate_cache()
    return sig


def _follow_loop(interval: float) -> None:
    last = None
    while True:
        try:
            last = _follow_step(last)
        except Exception:   # noqa: BLE001 - keep following
            pass
        time.sleep(interval)


def follow_system_timezone(interval: float = 5.0) -> bool:
    """2026-12-12 Claude：切换时区只改 /etc/localtime，已经在跑的进程里 time.localtime()、datetime.now()、
    time.strftime() 仍按启动时的时区算，直到有人调 tzset()（夜间调暗、温柔叫醒、语音里的「现在」都靠它们）。
    这里起一个后台线程，每隔几秒看一眼，文件变了就 tzset()。每个进程调一次就行；设了 $TZ 的进程不跟。"""
    if (os.environ.get('TZ') or '').strip() or not hasattr(time, 'tzset'):
        return False
    with _LOCK:
        if _FOLLOW['thread'] is not None:
            return True
        th = threading.Thread(target=_follow_loop, args=(max(1.0, float(interval)),), name='tz-follow', daemon=True)
        _FOLLOW['thread'] = th
    th.start()
    return True


def tz_key(tz=None) -> str:
    if tz is None:
        return read_system_timezone_name()
    if isinstance(tz, str):
        s = tz.strip()
        return s or DEFAULT_TZ
    k = getattr(tz, 'key', None)
    return str(k) if k else str(tz)


def local_now() -> datetime.datetime:
    return datetime.datetime.now(get_local_tz())


def local_dt(ts: float) -> datetime.datetime:
    return datetime.datetime.fromtimestamp(ts, tz=get_local_tz())


def is_china_timezone(tz=None) -> bool:
    return tz_key(tz) in _CHINA_TIMEZONES


def _tz_meta(tz_name: str) -> tuple[str, str, str]:
    row = _CURATED_MAP.get(tz_name)
    if row is not None:
        return row[1], row[2], row[3]
    parts = tz_name.split('/')
    city = parts[-1].replace('_', ' ')
    region = {
        'Asia': '亚洲',
        'America': '美洲',
        'Europe': '欧洲',
        'Australia': '大洋洲',
        'Pacific': '太平洋',
        'Atlantic': '大西洋',
        'Indian': '印度洋',
        'Africa': '非洲',
    }.get(parts[0], parts[0] if len(parts) > 1 else '')
    return city, city, region


def format_tz_info(tz_name: str | None = None, now_ts: float | None = None) -> TimezoneInfo:
    cur = tz_name.strip() if (isinstance(tz_name, str) and is_valid_timezone(tz_name)) else read_system_timezone_name()
    if cur not in VALID_TIMEZONES and canonical_timezone(cur) in VALID_TIMEZONES:
        cur = canonical_timezone(cur)   # 旧名显示成正式名和它的中文名
    z = _zoneinfo_for(cur)
    ts = time.time() if now_ts is None else float(now_ts)
    dt_now = datetime.datetime.fromtimestamp(ts, tz=z)
    off = dt_now.utcoffset() or datetime.timedelta(0)
    off_min = int(round(off.total_seconds() / 60))
    sign = '+' if off_min >= 0 else '-'
    hh, mm = divmod(abs(off_min), 60)
    off_str = f'UTC{sign}{hh:02d}:{mm:02d}'
    dst_td = dt_now.dst()
    is_dst = bool(dst_td and dst_td.total_seconds() > 0)
    zh, en, country = _tz_meta(cur)
    return {
        'timezone': cur,
        'label': zh,
        'en': en,
        'country': country,
        'offset': off_str,
        'offset_minutes': off_min,
        'abbr': dt_now.tzname() or off_str,
        'dst': is_dst,
        'china_holiday': is_china_timezone(cur),
        'local_time': dt_now.strftime('%Y-%m-%d %H:%M'),
        'local_iso': dt_now.isoformat(timespec='seconds'),
    }


def _items(tz_names, now_ts: float, lim: int) -> list[TimezoneEntry]:
    """搜索结果：旧名已换成正式名，同一个时区只出现一次。"""
    out: list[TimezoneEntry] = []
    seen: set[str] = set()
    for tz in tz_names:
        it = _make_search_item(tz, now_ts)
        if it['timezone'] in seen:
            continue
        seen.add(it['timezone'])
        out.append(it)
        if len(out) >= lim:
            break
    return out


def _make_search_item(tz_name: str, now_ts: float) -> TimezoneEntry:
    info = format_tz_info(tz_name, now_ts=now_ts)
    sub_parts = [p for p in (info['country'], info['timezone'], info['offset']) if p]
    if info['dst']:
        sub_parts.append('夏令时')
    return {
        'timezone': info['timezone'],
        'name': info['label'],
        'en': info['en'],
        'country': info['country'],
        'offset': info['offset'],
        'offset_minutes': info['offset_minutes'],
        'dst': info['dst'],
        'local_time': info['local_time'],
        'sub': ' · '.join(sub_parts),
    }


_CN_DIGIT = {'一': 1, '二': 2, '两': 2, '三': 3, '四': 4, '五': 5, '六': 6, '七': 7, '八': 8, '九': 9, '十': 10,
             '十一': 11, '十二': 12}
_RE_OFFSET_Q = re.compile(r'^(?:utc|gmt)?([+\-])(\d{1,2})(?:[:：.]?(\d{2}))?$')
_RE_CN_ZONE_Q = re.compile(r'^(东|西)(\d{1,2}|十[一二]?|[一二两三四五六七八九十])区$')
_AREAS = ('Africa/', 'America/', 'Antarctica/', 'Asia/', 'Atlantic/', 'Australia/', 'Europe/', 'Indian/', 'Pacific/')


def parse_offset_query(query: str) -> int | None:
    """「UTC+8」「gmt-5」「+5:30」「东八区」「零时区」→ 比 UTC 快多少分钟；不像时差的返回 None。
    2026-12-12 Claude：以前「GMT+8」搜出来的是 Etc/GMT+8（按 POSIX 的反号，其实是西八区），「UTC+8」「东八区」什么也搜不到。"""
    s = (query or '').strip().lower()
    for a, b in (('－', '-'), ('−', '-'), ('＋', '+'), (' ', ''), ('\u3000', '')):
        s = s.replace(a, b)
    if not s:
        return None
    if s in ('零时区', '中时区', '0时区'):
        return 0
    m = _RE_CN_ZONE_Q.fullmatch(s)
    if m:
        n = int(m.group(2)) if m.group(2).isdigit() else _CN_DIGIT.get(m.group(2))
        if n is None or not 0 <= n <= 12:
            return None
        return n * 60 if m.group(1) == '东' else -n * 60
    m = _RE_OFFSET_Q.fullmatch(s)
    if not m:
        return None
    h, mi = int(m.group(2)), int(m.group(3) or 0)
    if mi >= 60:
        return None
    total = h * 60 + mi
    total = total if m.group(1) == '+' else -total
    return total if -12 * 60 <= total <= 14 * 60 else None


def _offset_min_at(tz_name: str, ts: float) -> int | None:
    try:
        off = datetime.datetime.fromtimestamp(ts, tz=_zoneinfo_for(tz_name)).utcoffset()
    except (OverflowError, OSError, ValueError):
        return None
    return None if off is None else int(round(off.total_seconds() / 60))


def _zones_at_offset(off_min: int, lim: int, ts: float) -> list[str]:
    out = [row[0] for row in CURATED_TIMEZONES
           if row[0] != 'UTC' and is_valid_timezone(row[0]) and _offset_min_at(row[0], ts) == off_min]
    if off_min == 0 and is_valid_timezone('UTC'):
        out.append('UTC')
    if len(out) < lim:
        seen = set(out)
        for tz in sorted(VALID_TIMEZONES):
            if tz in seen or not tz.startswith(_AREAS) or tz in ZONE_LINKS:
                continue
            if _offset_min_at(tz, ts) == off_min:
                out.append(tz)
                if len(out) >= lim:
                    break
    return out[:lim]


_SEARCH_NAMES: list[str] = []


def _search_names() -> list[str]:
    """正式名 + 指向正式名的旧名（搜 calcutta、saigon、kiev 也能找到，结果里换成正式名）。"""
    if not _SEARCH_NAMES:
        extra = {a for a in ZONE_LINKS if a not in VALID_TIMEZONES and canonical_timezone(a) in VALID_TIMEZONES}
        _SEARCH_NAMES.extend(sorted(VALID_TIMEZONES | extra))
    return _SEARCH_NAMES


def list_major_timezones(now_ts: float | None = None, include_current: bool = True) -> list[TimezoneEntry]:
    """Return the compact major-city timezone list for default dropdowns (plus current tz if non-major)."""
    ts = time.time() if now_ts is None else float(now_ts)
    picks: list[str] = []
    if include_current:
        cur_tz = read_system_timezone_name()
        if cur_tz and is_valid_timezone(cur_tz):
            picks.append(cur_tz)
    for tz in MAJOR_TIMEZONES:
        if tz not in picks and (tz in VALID_TIMEZONES or is_valid_timezone(tz)):
            picks.append(tz)
    return _items(picks, ts, len(picks))


def search_timezones(query: str = '', limit: int = 24, now_ts: float | None = None) -> list[TimezoneEntry]:
    try:
        lim = max(1, min(60, int(limit or 24)))
    except (TypeError, ValueError):
        lim = 24
    ts = time.time() if now_ts is None else float(now_ts)
    q = (query or '').strip().lower()[:64]
    cur_tz = read_system_timezone_name()

    off_q = parse_offset_query(q) if q else None
    if off_q is not None:
        return _items(_zones_at_offset(off_q, lim + 4, ts), ts, lim)

    if not q:
        picks: list[str] = []
        if cur_tz and is_valid_timezone(cur_tz):
            picks.append(cur_tz)
        for row in CURATED_TIMEZONES:
            if row[0] not in picks and (row[0] in VALID_TIMEZONES or is_valid_timezone(row[0])):
                picks.append(row[0])
                if len(picks) >= lim + 4:
                    break
        return _items(picks, ts, lim)

    # Exact / prefix / substring matches across curated list first
    ranked: list[tuple[int, str]] = []
    seen: set[str] = set()
    for idx, (tz, zh, en, country, kw) in enumerate(CURATED_TIMEZONES):
        if tz not in VALID_TIMEZONES and not is_valid_timezone(tz):
            continue
        tz_l = tz.lower()
        zh_l = zh.lower()
        en_l = en.lower()
        country_l = country.lower()
        hay = f'{tz_l} {zh_l} {en_l} {country_l} {kw.lower()}'
        if q not in hay:
            continue
        if q in (tz_l, zh_l, en_l):
            score = 0
        elif tz_l.split('/')[-1].startswith(q) or en_l.startswith(q) or zh_l.startswith(q):
            score = 1
        elif q in zh_l or q in en_l or q in tz_l:
            score = 2
        else:
            score = 3
        ranked.append((score * 1000 + idx, tz))
        seen.add(tz)

    ranked.sort(key=lambda x: x[0])
    out_tzs = [tz for _, tz in ranked[:lim + 4]]

    if len(out_tzs) < lim + 4:
        q_norm = q.replace(' ', '_')
        allow_etc = q.startswith(('etc', 'gmt'))
        tail_hits: list[tuple[int, str]] = []
        for tz in _search_names():
            if tz in seen or not is_valid_timezone(tz):
                continue
            tz_l = tz.lower()
            if tz_l.startswith('etc/') and not allow_etc:
                continue
            if q in tz_l or q_norm in tz_l:
                tail_name = tz_l.split('/')[-1]
                sc = 0 if tail_name.startswith(q_norm) else (1 if '/' in tz_l else 2)
                real = canonical_timezone(tz)
                if real != tz and not tz_l.startswith('etc/') and is_valid_timezone(real):
                    tz = real
                tail_hits.append((sc, tz))
        tail_hits.sort(key=lambda x: (x[0], x[1]))
        for _, tz in tail_hits:
            if tz in out_tzs:
                continue
            out_tzs.append(tz)
            if len(out_tzs) >= lim + 4:
                break

    return _items(out_tzs, ts, lim)
