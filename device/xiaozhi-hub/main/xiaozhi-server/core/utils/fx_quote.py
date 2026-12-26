"""小智问汇率：「100 美元是多少人民币」「今天日元汇率」。

2026-12-23 Claude r108。用本机「汇率换算」页的同一份数据（home 服务 /api/home/fx，半小时内取过的直接用，否则现取），
不走网页搜索：又快又准，和屏幕上看到的一样。只认纯粹的换算 / 汇率问题；走势、原因这些照旧上网搜。
"""

from __future__ import annotations

import math
import re
import time

NAMES = {
    "CNY": "人民币", "USD": "美元", "EUR": "欧元", "JPY": "日元", "HKD": "港币", "GBP": "英镑", "AUD": "澳元", "CAD": "加元",
    "SGD": "新加坡元", "KRW": "韩元", "TWD": "新台币", "THB": "泰铢", "CHF": "瑞士法郎", "NZD": "新西兰元", "MYR": "马来西亚林吉特",
    "MOP": "澳门元", "RUB": "俄罗斯卢布", "VND": "越南盾", "PHP": "菲律宾比索", "IDR": "印尼盾", "INR": "印度卢比",
    "AED": "阿联酋迪拉姆", "SAR": "沙特里亚尔", "BRL": "巴西雷亚尔", "MXN": "墨西哥比索", "TRY": "土耳其里拉", "ZAR": "南非兰特",
    "SEK": "瑞典克朗", "NOK": "挪威克朗", "DKK": "丹麦克朗", "PLN": "波兰兹罗提",
}
_ALIAS = {
    "RMB": "CNY", "中国元": "CNY", "美金": "USD", "美刀": "USD", "日币": "JPY", "日圆": "JPY", "港元": "HKD", "港纸": "HKD", "澳币": "AUD",
    "澳大利亚元": "AUD", "加币": "CAD", "加拿大元": "CAD", "新币": "SGD", "坡币": "SGD", "韩币": "KRW", "韩圆": "KRW", "台币": "TWD",
    "泰币": "THB", "瑞郎": "CHF", "纽币": "NZD", "纽元": "NZD", "林吉特": "MYR", "马币": "MYR", "令吉": "MYR", "澳门币": "MOP", "葡币": "MOP",
    "卢布": "RUB", "印尼卢比": "IDR", "印度尼西亚盾": "IDR", "卢比": "INR", "迪拉姆": "AED", "里亚尔": "SAR", "雷亚尔": "BRL", "里拉": "TRY",
    "兰特": "ZAR", "兹罗提": "PLN",
}
_CODE = {**{zh: c for c, zh in NAMES.items()}, **{c: c for c in NAMES}, **_ALIAS}
_CN = {c: i for i, c in enumerate("零一二三四五六七八九")} | {"两": 2, "〇": 0}
_UNIT = {"十": 10, "百": 100, "千": 1000, "万": 10000, "亿": 100000000}
_NUM = r"(?:\d[\d,，]*(?:\.\d+)?|[零〇一二两三四五六七八九十百千万亿点]+)(?:\s*[十百千万亿]+)?"
_CUR_RE = re.compile(rf"(?P<n>{_NUM})?\s*(?:块|元)?\s*(?P<c>{'|'.join(sorted(map(re.escape, _CODE), key=len, reverse=True))})", re.I)
_CUE = re.compile(r"汇率|汇价|牌价|外汇|中间价|兑|换|折|合|等于|相当于|是多少|多少|几块|值|exchange|rate|\bto\b", re.I)
# 去掉这些词以后还剩别的内容，就不是单纯的换算（「iPhone 在美国卖多少美元」要去搜）
_PLAIN = re.compile(
    r"今天|今日|现在|当前|目前|最新|实时|即时|最近|这会儿|一下|查询|查一查|查查|查|请问|帮我|看看|告诉我|的|是|了|约|大概|大约|差不多|"
    r"多少|几块钱?|几|汇率|汇价|牌价|外汇|中间价|兑换|兑|换算|换成|换到|换|折合|折算|折成|折|相当于|等于|合成|合|能|可以|可|会|要|"
    r"行情|价格|报价|市场|银行|人民|元|块|钱|币|对|和|跟|与|到|成|把|给|用|一共|有|值|个|多|exchange|rate|to|"
    r"\d{4}年|\d{1,2}月|\d{1,2}[日号]|\d+(?:\.\d+)?|[\s，。、？?！!,.：:；;/（）()=~\-]", re.I)
_ELSE = re.compile(r"走势|趋势|升值|贬值|为什么|原因|预测|会不会|要不要|合适|划算|新闻|历史|去年|昨天|上周|上个?月")
MAIN = ("USD", "EUR", "JPY", "HKD", "GBP", "CAD")


def number(s: str) -> float | None:
    """「100」「1.5万」「一百」「两千五」「三万五千」→ 数字；看不懂返回 None。"""
    s = re.sub(r"[,，\s]", "", s or "")
    if not s:
        return None
    m = re.fullmatch(r"(\d+(?:\.\d+)?)([十百千万亿]*)", s)
    if not m and "点" in s:
        m = re.fullmatch(r"([零〇一二两三四五六七八九十百千万]+)点([零〇一二三四五六七八九]+)([十百千万亿]*)", s)
        if not m:
            return None
        whole = number(m[1])
        if whole is None:
            return None
        v = whole + float("0." + "".join(str(_CN[c]) for c in m[2]))
        for u in m[3]:
            v *= _UNIT[u]
        return v if math.isfinite(v) else None
    if m:
        v = float(m[1])
        for u in m[2]:
            v *= _UNIT[u]
        return v if math.isfinite(v) else None
    total = part = digit = 0.0
    last = 0
    for ch in s:
        if ch in _CN:
            digit, last = _CN[ch], (last if ch not in "零〇" else 0)
        elif ch in "十百千":
            part += (digit or (1 if ch == "十" else 0)) * _UNIT[ch]
            digit, last = 0, _UNIT[ch]
        elif ch in "万亿":
            total = (total + part + digit) * _UNIT[ch]
            part = digit = 0.0
            last = _UNIT[ch]
        else:
            return None
    # 「两百五」「三千二」「一万五」：末尾的数是下一位的
    return total + part + (digit * last / 10 if digit and last >= 100 else digit)


def parse(text: str) -> dict | None:
    """单纯在问汇率或换算 → {'amount', 'pairs': [(从, 到), …]}；不是就 None。"""
    t = str(text or "").strip()
    if not t or len(t) > 60 or _ELSE.search(t) or not _CUE.search(t):
        return None
    codes, amount, amount_of = [], None, None
    for m in _CUR_RE.finditer(t):
        c = _CODE.get(m["c"]) or _CODE.get(m["c"].upper())
        if c not in codes:
            codes.append(c)
        n = number(m["n"]) if m["n"] else None
        if n is not None and math.isfinite(n) and 0 < n <= 1e12 and amount is None:
            amount, amount_of = n, c
    rest = _PLAIN.sub("", _CUR_RE.sub("", t))
    if len(rest) > 1:
        return None
    if not codes:
        return {"amount": None, "pairs": [(c, "CNY") for c in MAIN]} if re.search(r"汇率|外汇", t) else None
    if codes == ["CNY"]:
        return {"amount": amount, "pairs": [("CNY", c) for c in MAIN]} if (amount or re.search(r"汇率|外汇", t)) else None
    if amount_of:
        others = [c for c in codes if c != amount_of] or ["CNY"]
        return {"amount": amount, "pairs": [(amount_of, c) for c in others[:6]]}
    if len(codes) == 2:
        return {"amount": None, "pairs": [(codes[0], codes[1])]}
    return {"amount": None, "pairs": [(c, "CNY") for c in codes[:6] if c != "CNY"]}


def _n(v: float) -> str:
    if v >= 1000:
        s = f"{v:,.2f}"
    elif v >= 1:
        s = f"{v:.4f}" if v < 100 else f"{v:.2f}"
    else:
        s = f"{v:.4g}" if v >= 1e-4 else f"{v:.8f}"
    return s.rstrip("0").rstrip(".") if "." in s else s


def render(ask: dict, data: dict, now: float | None = None) -> str:
    """把换算结果写成给大模型照念的几行；没有可用的汇率返回空。"""
    rates = data.get("rates") if isinstance(data, dict) and data.get("ok") else None
    if not isinstance(rates, dict) or data.get("builtin"):
        return ""
    lines = []
    for a, b in ask["pairs"]:
        ra, rb = rates.get(a), rates.get(b)
        if (isinstance(ra, bool) or isinstance(rb, bool)
                or not isinstance(ra, (int, float)) or not isinstance(rb, (int, float))
                or not math.isfinite(ra) or not math.isfinite(rb) or ra <= 0 or rb <= 0):
            continue
        one, na, nb = rb / ra, NAMES[a], NAMES[b]
        if ask.get("amount"):
            amt = ask["amount"]
            if isinstance(amt, bool) or not isinstance(amt, (int, float)) or not math.isfinite(amt) or amt <= 0:
                continue
            lines.append(f"- {_n(amt)} {na} = {amt * one:,.2f} {nb}（1 {na} = {_n(one)} {nb}）")
        elif one < 0.1:
            lines.append(f"- 100 {na} = {_n(100 * one)} {nb}；1 {nb} = {_n(1 / one)} {na}")
        else:
            lines.append(f"- 1 {na} = {_n(one)} {nb}；100 {na} = {_n(100 * one)} {nb}")
    if not lines:
        return ""
    at = float(data.get("updated_at") or 0)
    when = time.strftime("%m月%d日 %H:%M", time.localtime(at)) if at else ""
    old = bool(data.get("offline")) or (now or time.time()) - at > 86400
    head = f"【汇率（{'没连上网，这是 ' + when + ' 的，要告诉用户' if old else '实时，' + when + ' 更新'}）】"
    return "\n".join([head, *lines, "这是市场价，银行柜台换的价格会差一点。"])


async def quote(ask: dict) -> str:
    from core.agent import fast_time

    try:
        data = await fast_time._fetch_json("http://127.0.0.1:8095/api/home/fx?max_age=1800", 8.0)
        return render(ask, data or {})
    except Exception:   # 本机这条路不通，就照原来的办法上网搜
        return ""
