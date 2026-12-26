"""Device tools the hub's models may call (MCP over the xiaozhi channel): speaker volume, sleep hours,
screen brightness, countdowns / alarms / reminders and their volume.

For alarms the model passes what the user meant (a duration, or a clock time with a date, a repeat
rule, what it is about); the device works out the time point and answers with it for the model to
repeat (alarms.py)."""
import asyncio
import json
import logging
import math
import re
import time

from . import bridge, plugins as _plugins

log = logging.getLogger(__name__)
_NATIVE_ECOSYSTEM_TOOLS = True

TOOLS = [
    {
        'name': 'self.audio_speaker.set_volume',
        'description': '设置或微调扬声器音量（0-100），传 volume 或 change 其一即可（勿先读音量）。',
        'inputSchema': {'type': 'object',
                        'properties': {'volume': {'type': 'integer', 'minimum': 0, 'maximum': 100},
                                       'change': {'type': 'integer', 'minimum': -100, 'maximum': 100,
                                                  'description': '相对加减值'}}},
    },
    {
        'name': 'self.audio_speaker.get_volume',
        'description': '读取扬声器当前音量（0-100）。',
        'inputSchema': {'type': 'object', 'properties': {}},
    },
    {
        'name': 'self.screen.set_brightness',
        'description': '调节屏幕亮度（0-100），传 brightness 或 change 其一即可（调后切手动保持；息屏或深浅主题用 self.screen.display）。',
        'inputSchema': {'type': 'object',
                        'properties': {'brightness': {'type': 'integer', 'minimum': 0, 'maximum': 100},
                                       'change': {'type': 'integer', 'minimum': -100, 'maximum': 100,
                                                  'description': '相对加减值'}}},
    },
    {
        'name': 'self.screen.display',
        'description': '控制屏幕开关(power: off息屏/on亮屏)、深浅主题(theme: dark/light/auto)、自动亮度(auto_brightness)及亮度。',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'power': {'type': 'string', 'enum': ['off', 'on'], 'description': 'off=说完立即息屏，on=亮屏'},
                'theme': {'type': 'string', 'enum': ['dark', 'light', 'auto'], 'description': 'dark深色/light浅色/auto自动'},
                'auto_brightness': {'type': 'boolean', 'description': '环境光自动亮度'},
                'brightness': {'type': 'integer', 'minimum': 0, 'maximum': 100, 'description': '可选亮度 0-100'},
                'change': {'type': 'integer', 'minimum': -100, 'maximum': 100, 'description': '可选相对增减'},
            },
        },
    },
    {
        'name': 'self.screen.get_brightness',
        'description': '读取屏幕当前亮度（level: 0-100）。',
        'inputSchema': {'type': 'object', 'properties': {}},
    },
    {
        'name': 'self.screen.navigate',
        'description': (
            '切换屏幕页面或返回主页。【铁律：用户要求回主页/回桌面/退出当前页/关闭页面时必须调本工具传 page="home"，严禁仅口头说已返回！】'
            '支持：主页(home)、网易云音乐(music)、电台(radio)、服务器监控(server)、工具箱(tools)、计算器(calculator)、'
            '英语词典与48音标(dictionary，可传query)、双孩课表(schedule)、汇率(fx)、天气(weather，可传city)、闹钟(alarms)、'
            '留言板(messages)、吃药提醒(checkins)、倒数日(countdown)、计时专注(timer)、助眠(sleep)、系统设置(settings，可传section)。'
        ),
        'inputSchema': {
            'type': 'object',
            'properties': {
                'page': {
                    'type': 'string',
                    'enum': ['home', 'music', 'radio', 'server', 'tools', 'calculator', 'dictionary', 'schedule', 'fx', 'weather', 'alarms', 'messages', 'checkins', 'countdown', 'timer', 'sleep', 'settings'],
                    'description': '目标页面（dictionary 含英语词典与48国际音标，fx=汇率，checkins=吃药提醒）',
                },
                'section': {
                    'type': 'string',
                    'enum': ['display', 'sound', 'net', 'voice', 'chat', 'weather', 'music', 'plugins', 'sys'],
                    'description': '可选：settings 直达分区（display/sound/net/voice/chat/weather/music/plugins/sys）',
                },
                'city': {
                    'type': 'string',
                    'description': '可选：weather 指定城市名',
                },
                'query': {
                    'type': 'string',
                    'description': '可选：dictionary 自动查询词或「音标」',
                },
            },
            'required': ['page'],
        },
    },
    {
        'name': 'self.alarm.create',
        'description': '新建大音量响铃闹钟（起床/准点叫醒）。【优先规则：倒计时/秒表优先用 self.home.timer；日常事项提醒优先用 self.home.reminder；仅需持续响铃用本工具。只传用户时间，按返回的 when 与 repeat 复述。】'
                       '钟点传 time(HH:MM)+days_from_today(0今/1明/2后) 或 date(YYYY-MM-DD)；延时传 hours/minutes/seconds。'
                       '改已有的闹钟：传它的 id（先 list）和要改的几项，没传的照旧。'
                       'repeat：daily每天；workdays工作日（按法定放假与调休；仅周一至五用 weekly+weekdays[1-5]）；weekly+weekdays(1-7)；monthly+month_day。',
        'inputSchema': {'type': 'object',
                        'properties': {'kind': {'type': 'string', 'enum': ['timer', 'alarm', 'reminder']},
                                       'hours': {'type': 'number'}, 'minutes': {'type': 'number'},
                                       'seconds': {'type': 'number'},
                                       'time': {'type': 'string', 'description': 'HH:MM，24小时制'},
                                       'days_from_today': {'type': 'integer', 'minimum': 0},
                                       'date': {'type': 'string', 'description': 'YYYY-MM-DD'},
                                       'repeat': {'type': 'string', 'enum': ['daily', 'workdays', 'weekly', 'monthly']},
                                       'weekdays': {'type': 'array', 'items': {'type': 'integer', 'minimum': 1, 'maximum': 7}},
                                       'month_day': {'type': 'integer', 'minimum': 1, 'maximum': 31},
                                       'label': {'type': 'string'}, 'say': {'type': 'string'}, 'id': {'type': 'integer'}},
                        'required': ['kind']},
    },
    {
        'name': 'self.alarm.list',
        'description': '列出待响铃闹钟(id/type/when/in/repeat/label)；查日常提醒用 self.home.reminder。',
        'inputSchema': {'type': 'object',
                        'properties': {'kind': {'type': 'string', 'enum': ['timer', 'alarm', 'reminder'],
                                                'description': '可选过滤类型'}}},
    },
    {
        'name': 'self.alarm.cancel',
        'description': '取消闹钟：传 id（先 list 获取），全部取消传 all=true（计时用 self.home.timer，日常提醒用 self.home.reminder）。',
        'inputSchema': {'type': 'object',
                        'properties': {'id': {'type': 'integer'}, 'all': {'type': 'boolean'},
                                       'kind': {'type': 'string', 'enum': ['timer', 'alarm', 'reminder']}}},
    },
    {
        'name': 'self.alarm.snooze',
        'description': '小睡延时：将正在响或 15 分钟内响过的闹钟延后 minutes 分钟（默认 10）再响；返回 success=false 则问是否新建闹钟。',
        'inputSchema': {'type': 'object',
                        'properties': {'minutes': {'type': 'integer', 'minimum': 1, 'maximum': 60}}},
    },
    {
        'name': 'self.alarm.set_volume',
        'description': '设置闹钟响铃音量（0-100，独立于对话音量），传 volume 或 change 其一。',
        'inputSchema': {'type': 'object',
                        'properties': {'volume': {'type': 'integer', 'minimum': 0, 'maximum': 100},
                                       'change': {'type': 'integer', 'minimum': -100, 'maximum': 100}}},
    },
    {
        'name': 'self.alarm.get_volume',
        'description': '读取闹钟音量（0-100）。',
        'inputSchema': {'type': 'object', 'properties': {}},
    },
    *bridge.MUSIC_TOOLS,
]

ALARM_WHEN = ('hours', 'minutes', 'seconds', 'time', 'date', 'days_from_today')


def _alarm_args(args):
    """self.alarm.create's arguments as Client.create_alarm takes them."""
    rule = args.get('repeat')
    if isinstance(rule, dict):
        repeat = dict(rule)
        if repeat.get('days') is None and args.get('weekdays') is not None:
            repeat['days'] = args.get('weekdays')
        if repeat.get('day') is None and args.get('month_day') is not None:
            repeat['day'] = args.get('month_day')
    elif rule:
        repeat = {'type': rule, 'days': args.get('weekdays'), 'day': args.get('month_day')}
    else:
        repeat = None
    return {'kind': args.get('kind'), 'label': args.get('label') or '', 'say': args.get('say') or '',
            'repeat': repeat, **{k: args[k] for k in ALARM_WHEN if args.get(k) is not None}}


def _brief(view):
    return {k: view[k] for k in ('id', 'type', 'label', 'when', 'in', 'repeat') if view.get(k) not in (None, '')}


_VOL_RE = re.compile(r'([\d.]+)')
_ORIG_SUBPROC_EXEC = asyncio.create_subprocess_exec
_VOL_MEMO = [0.0, None]


async def _wpctl_rc(*args):
    try:
        p = await asyncio.create_subprocess_exec(
            'wpctl', *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
        )
    except OSError:
        return -1, ''
    try:
        out, _ = await asyncio.wait_for(p.communicate(), timeout=5.0)
        return p.returncode, out.decode()
    except BaseException as exc:
        try:
            p.kill()
        except ProcessLookupError:
            pass
        try:
            await p.wait()
        except Exception:
            pass
        if isinstance(exc, asyncio.TimeoutError):
            return -1, ''
        raise


async def _wpctl(*args):
    return (await _wpctl_rc(*args))[1]


_ORIG_WPCTL_CODE = _wpctl.__code__


async def sink_ready():
    out = await _wpctl('inspect', '@DEFAULT_AUDIO_SINK@')
    return bool(out and 'auto_null' not in out)


async def get_volume():
    use_memo = (_wpctl.__code__ is _ORIG_WPCTL_CODE and asyncio.create_subprocess_exec is _ORIG_SUBPROC_EXEC)
    if use_memo and _VOL_MEMO[1] is not None and (time.monotonic() - _VOL_MEMO[0]) < 1.5:
        return _VOL_MEMO[1]
    m = _VOL_RE.search(await _wpctl('get-volume', '@DEFAULT_AUDIO_SINK@'))
    vol = round(float(m.group(1)) * 100) if m else None
    if use_memo and vol is not None:
        _VOL_MEMO[0] = time.monotonic()
        _VOL_MEMO[1] = vol
    return vol


async def set_volume(volume):
    v = max(0, min(100, int(volume)))
    if _wpctl.__code__ is _ORIG_WPCTL_CODE and asyncio.create_subprocess_exec is _ORIG_SUBPROC_EXEC:
        rc, _ = await _wpctl_rc('set-volume', '@DEFAULT_AUDIO_SINK@', f'{v / 100:.2f}')
        if rc == 0:
            _VOL_MEMO[0] = time.monotonic()
            _VOL_MEMO[1] = v
        else:
            _VOL_MEMO[0] = 0.0
            _VOL_MEMO[1] = None
        return
    await _wpctl('set-volume', '@DEFAULT_AUDIO_SINK@', f'{v / 100:.2f}')


def _dumps(value):
    return json.dumps(value, ensure_ascii=False)


def _as_bool(value) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ('true', '1', 'yes')
    return False


async def handle(payload, client=None):
    """One JSON-RPC request from the hub; returns the reply payload (None for notifications)."""
    if not isinstance(payload, dict):
        return None
    raw_params = payload.get('params')
    params = raw_params if isinstance(raw_params, dict) else {}
    method, req_id = payload.get('method'), payload.get('id')
    if req_id is None:
        return None

    def result(value):
        return {'jsonrpc': '2.0', 'id': req_id, 'result': value}

    def error(message):
        return {'jsonrpc': '2.0', 'id': req_id, 'error': {'code': -32601, 'message': message}}

    if method == 'initialize':
        return result({'protocolVersion': '2024-11-05', 'capabilities': {'tools': {}},
                       'serverInfo': {'name': 'thinksmart-client', 'version': '0.1.0'}})
    if method == 'tools/list':
        dis = _plugins.disabled_mcp_tools()
        tools_out = [t for t in TOOLS if t.get('name') not in dis] if dis else TOOLS
        return result({'tools': tools_out})
    if method == 'tools/call':
        name = params.get('name')
        raw_args = params.get('arguments')
        if isinstance(raw_args, str):
            try:
                raw_args = json.loads(raw_args)
            except Exception:
                raw_args = {}
        args = raw_args if isinstance(raw_args, dict) else {}
        if name in _plugins.disabled_mcp_tools():
            return result({'content': [{'type': 'text', 'text': _dumps({
                'success': False,
                'error': '该功能插件已在「设置 → 插件中心」关闭，如需使用请先在设置或管理后台重新开启。',
            })}], 'isError': False})
        if name == 'self.music.control' and client and str(args.get('action') or '').strip().lower() in ('close_ui', 'close', 'home', 'back', 'exit', '回主页', '主界面'):
            try:
                return result({'content': [{'type': 'text', 'text': _dumps(client.navigate_screen('home'))}], 'isError': False})
            except Exception as e:
                log.exception('music close_ui navigate failed')
                return result({'content': [{'type': 'text', 'text': str(e)}], 'error': str(e), 'isError': True})
        if name in bridge._MY_TOOLS:
            try:
                txt = await bridge.dispatch_ecosystem_tool(name, args)
                return result({'content': [{'type': 'text', 'text': txt}], 'isError': False})
            except Exception as e:
                log.exception('ecosystem tool %s failed', name)
                return result({'content': [{'type': 'text', 'text': str(e)}], 'error': str(e), 'isError': True})
        try:
            if name == 'self.audio_speaker.set_volume' and client:
                raw_vol = args.get('volume')
                raw_chg = args.get('change')
                if (raw_vol is None or isinstance(raw_vol, bool)) and (raw_chg is None or isinstance(raw_chg, bool)):
                    raise ValueError('要传有效的 volume 或 change 参数')
                if raw_vol is not None and not isinstance(raw_vol, bool):
                    target_vol = raw_vol
                else:
                    f_chg = float(raw_chg)
                    if not math.isfinite(f_chg):
                        raise ValueError('change 必须是有限数字')
                    cur_v = await client.device_volume()
                    base_v = cur_v if isinstance(cur_v, (int, float)) else getattr(client, 'volume', 50)
                    target_vol = max(0, min(100, int(round(base_v + f_chg))))
                text = json.dumps({'success': True, 'volume': await client.set_volume(target_vol, 'voice')})
            elif name == 'self.audio_speaker.get_volume' and client:
                text = json.dumps({'volume': await client.device_volume()})
            elif name == 'self.screen.set_brightness' and client:
                if any(args.get(k) is not None for k in ('power', 'theme', 'auto_brightness')):
                    text = _dumps(await client.control_display(
                        power=args.get('power'),
                        auto_brightness=_as_bool(args.get('auto_brightness')) if 'auto_brightness' in args else None,
                        theme=args.get('theme'),
                        level=args.get('brightness'),
                        change=args.get('change'),
                    ))
                else:
                    text = json.dumps({'success': True, **await client.set_brightness(
                        level=args.get('brightness'), change=args.get('change'))})
            elif name == 'self.screen.display' and client:
                ab_arg = _as_bool(args.get('auto_brightness')) if args.get('auto_brightness') is not None else None
                text = _dumps(await client.control_display(
                    power=args.get('power'),
                    auto_brightness=ab_arg,
                    theme=args.get('theme'),
                    level=args.get('brightness'),
                    change=args.get('change'),
                ))
            elif name == 'self.screen.get_brightness' and client:
                text = json.dumps(client.brightness())
            elif name == 'self.screen.navigate' and client:
                nav_page = args.get('page', 'home')
                nav_pid = _plugins.plugin_for_nav_page(nav_page)
                if nav_pid and not _plugins.is_plugin_enabled(nav_pid):
                    text = _dumps({'success': False, 'error': '该页面对应的功能插件当前已关闭，如需使用请先在「设置 → 插件中心」或管理后台重新开启。'})
                else:
                    text = _dumps(client.navigate_screen(
                        page=nav_page,
                        section=args.get('section'),
                        city=args.get('city'),
                        query=args.get('query'),
                    ))
            elif name == 'self.alarm.create' and client:
                # 线上真实语音会话若误把纯倒计时发给 self.alarm.create(kind='timer')，优先桥接到主页大屏圆环计时器
                if (
                    args.get('kind') == 'timer'
                    and args.get('id') is None
                    and not args.get('time')
                    and not args.get('date')
                    and args.get('days_from_today') is None
                    and not args.get('repeat')
                    and not any(isinstance(args.get(k), bool) for k in ('hours', 'minutes', 'seconds'))
                    and _plugins.is_plugin_enabled('focus')
                    and getattr(getattr(client, 'hub', None), 'connected', False)
                ):
                    try:
                        raw_s = (
                            float(args.get('hours') or 0) * 3600
                            + float(args.get('minutes') or 0) * 60
                            + float(args.get('seconds') or 0)
                        )
                        tot_s = int(round(raw_s)) if math.isfinite(raw_s) else -1
                    except (TypeError, ValueError, OverflowError):
                        tot_s = -1
                    if 5 <= tot_s <= 10800:
                        try:
                            htxt = await bridge.dispatch_ecosystem_tool('self.home.timer', {
                                'action': 'start',
                                'mode': 'countdown',
                                'seconds': tot_s,
                                'label': str(args.get('label') or '').strip()[:24],
                            })
                            h_ok = False
                            if isinstance(htxt, str) and htxt.strip():
                                if htxt.lstrip().startswith('{'):
                                    try:
                                        hj = json.loads(htxt)
                                        h_ok = isinstance(hj, dict) and hj.get('ok') is not False and not hj.get('error')
                                    except Exception:
                                        h_ok = False
                                else:
                                    h_ok = ('失败' not in htxt and '不可用' not in htxt)
                            if h_ok:
                                return result({'content': [{'type': 'text', 'text': _dumps({
                                    'success': True, 'routed': 'self.home.timer',
                                    'type': '主页倒计时', 'seconds': tot_s,
                                    'label': str(args.get('label') or '').strip(), 'message': htxt,
                                })}], 'isError': False})
                        except Exception:
                            pass
                if args.get('id') is not None:
                    if type(args['id']) is not int and not (isinstance(args['id'], float) and args['id'].is_integer()):
                        raise ValueError('id 要是整数')
                    change = {k: v for k, v in _alarm_args(args).items() if k != 'kind' and v not in (None, '')}
                    text = _dumps({'success': True, 'changed': True, **_brief(await client.update_alarm(int(args['id']), **change))})
                    return result({'content': [{'type': 'text', 'text': text}], 'isError': False})
                made = await client.create_alarm(**_alarm_args(args))
                text = _dumps({'success': True, **_brief(made), **({'note': '本来就有这一条，没有重复添加'} if made.get('existing') else {})})
            elif name == 'self.alarm.list' and client:
                view = client.alarm_view()
                items = [_brief(i) for i in view['items'] if not args.get('kind') or i['kind'] == args['kind']]
                if args.get('kind') in (None, 'timer') and getattr(getattr(client, 'hub', None), 'connected', False):
                    ht = await asyncio.get_running_loop().run_in_executor(None, bridge.get_home_desk_timer)
                    if isinstance(ht, dict) and not (args.get('kind') == 'timer' and ht.get('mode') == 'stopwatch'):
                        rem_s = int(round(float(ht.get('remaining') or 0)))
                        el_s = int(round(float(ht.get('elapsed') or 0)))
                        items.insert(0, {
                            'id': 0,
                            'type': '主页正向计时' if ht.get('mode') == 'stopwatch' else '主页倒计时',
                            'phase': ht.get('phase'),
                            **(
                                {'elapsed_seconds': el_s}
                                if ht.get('mode') == 'stopwatch'
                                else {'in': f'{rem_s // 60}分{rem_s % 60}秒' if rem_s >= 60 else f'{rem_s}秒', 'remaining_seconds': rem_s}
                            ),
                            **({'label': ht['label']} if ht.get('label') else {}),
                        })
                text = _dumps({'items': items, 'missed_recently': len(view['missed']),
                               **({} if view['synced'] else {'note': '设备时间还没同步，闹钟暂停中'})})
            elif name == 'self.alarm.cancel' and client:
                all_flag = _as_bool(args.get('all'))
                raw_id = args.get('id')
                is_timer_kind = args.get('kind') == 'timer'
                if all_flag or (is_timer_kind and raw_id is None):
                    ids = [
                        i['id'] for i in client.alarm_view()['items']
                        if (not args.get('kind') or i['kind'] == args['kind'])
                        and not str(i.get('label') or '').startswith('吃药提醒 · ')
                    ]
                elif raw_id is not None:
                    if isinstance(raw_id, bool):
                        raise ValueError('id 要是整数')
                    if isinstance(raw_id, float) and not raw_id.is_integer():
                        raise ValueError('id 要是整数')
                    try:
                        ids = [int(raw_id)]
                    except (TypeError, ValueError, OverflowError):
                        raise ValueError('id 要是整数') from None
                else:
                    raise ValueError('要传 id，或者 all=true')
                if raw_id is not None:
                    med = next((i for i in client.alarm_view()['items'] if i['id'] in ids and str(i.get('label') or '').startswith('吃药提醒 · ')), None)
                    if med:
                        return result({'content': [{'type': 'text', 'text': _dumps({
                            'success': False, **_brief(med),
                            'reason': '这是吃药提醒，在屏幕的吃药提醒里操作或先暂停'})}], 'isError': False})
                hub_on = getattr(getattr(client, 'hub', None), 'connected', False)
                if is_timer_kind and raw_id is None and not all_flag and ids and hub_on:
                    ht = await asyncio.get_running_loop().run_in_executor(None, bridge.get_home_desk_timer)
                    main = [ht] if isinstance(ht, dict) and ht.get('mode') != 'stopwatch' else []
                    if len(ids) + len(main) > 1:
                        rows = [{'id': 0, 'type': '主页倒计时', **({'label': ht['label']} if ht.get('label') else {}),
                                 'remaining_seconds': int(round(float(ht.get('remaining') or 0)))} for ht in main]
                        rows += [_brief(i) for i in client.alarm_view()['items'] if i['id'] in ids]
                        return result({'content': [{'type': 'text', 'text': _dumps({
                            'success': False, 'items': rows,
                            'reason': f'有 {len(rows)} 个倒计时在走，问清楚取消哪一个再传它的 id；全部取消传 all=true'})}], 'isError': False})
                gone = [_brief(v) for v in [await client.delete_alarm(i) for i in ids if i != 0] if v]
                want_home_timer = (
                    (all_flag and args.get('kind') in (None, 'timer'))
                    or (is_timer_kind and raw_id is None and not gone)
                    or raw_id == 0
                )
                if want_home_timer and getattr(getattr(client, 'hub', None), 'connected', False):
                    def _probe_ht():
                        try:
                            return bridge.get_home_desk_timer(include_done=True)
                        except TypeError:
                            return bridge.get_home_desk_timer()
                    ht = await asyncio.get_running_loop().run_in_executor(None, _probe_ht)
                    if isinstance(ht, dict) and not (is_timer_kind and ht.get('mode') == 'stopwatch'):
                        htxt = await bridge.dispatch_ecosystem_tool('self.home.timer', {'action': 'stop'})
                        gone.append({
                            'id': 0,
                            'type': '主页正向计时' if ht.get('mode') == 'stopwatch' else '主页倒计时',
                            **({'label': ht['label']} if ht.get('label') else {}),
                            'message': htxt,
                        })
                text = _dumps({'success': True, 'cancelled': gone} if gone or all_flag else
                              {'success': False, 'reason': '当前没有正在运行的倒计时' if raw_id is None else f"没有 id 为 {raw_id} 的，先用 self.alarm.list 查"})
            elif name == 'self.alarm.snooze' and client:
                raw_min = args.get('minutes')
                if raw_min is None:
                    minutes = 10
                elif isinstance(raw_min, bool):
                    raise ValueError('延后时间要在 1 到 60 分钟之间')
                else:
                    try:
                        f_min = float(raw_min)
                    except (TypeError, ValueError, OverflowError):
                        raise ValueError('延后时间要在 1 到 60 分钟之间') from None
                    if not math.isfinite(f_min) or not f_min.is_integer() or not 1 <= int(f_min) <= 60:
                        raise ValueError('延后时间要在 1 到 60 分钟之间')
                    minutes = int(f_min)
                found = await client.snooze_alarm(minutes)
                text = _dumps({'success': True, 'minutes': minutes, 'snoozed': [_brief(v) for v in found]} if found else
                              {'success': False, 'reason': '现在没有正在响、也没有 15 分钟内响过的闹钟',
                               'suggest': f'问用户要不要设一个 {minutes} 分钟后的闹钟（self.alarm.create）'})
            elif name == 'self.alarm.set_volume' and client:
                if args.get('volume') is None and args.get('change') is None:
                    raise ValueError('要传 volume 或 change')
                vol = await client.set_alarm_volume(volume=args.get('volume'), change=args.get('change'))
                text = _dumps({'success': True, 'volume': vol, **({} if vol else {'note': '音量是 0，闹钟到点只亮屏、没有声音，提醒用户一句'})})
            elif name == 'self.alarm.get_volume' and client:
                text = json.dumps({'volume': client.alarm_volume})
            else:
                return error(f'Unknown tool: {name}')
        except Exception as e:
            log.exception('tool %s failed', name)
            return result({'content': [{'type': 'text', 'text': str(e)}], 'error': str(e), 'isError': True})
        return result({'content': [{'type': 'text', 'text': text}], 'isError': False})
    return error(f'Method not implemented: {method}')
