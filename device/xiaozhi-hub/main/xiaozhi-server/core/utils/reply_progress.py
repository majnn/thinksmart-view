"""被打断的回复只把播出去的部分记进上下文。

原来模型生成多少就记多少：回复一般生成得比播得快，打断时整段早已写进对话，模型以为用户全听到了。

做法：
- 每轮记下每句话在这轮音频里从第几毫秒开始（音频按每包 60ms 发，sendAudioMessage 的顺序就是播放顺序）；
- 打断时设备报告这一轮已经播了多少毫秒（abort 消息里的 played_ms）；没报告的设备按"已发出的音频 − 估算的设备缓冲"算；
- 播完的句子整句保留，正在播的那句按已播时长占这句时长的比例截字（近似按字），末尾加"……"；
- 对话里这一轮的助手回复换成这段话；
- 一个字都没播出（思考中打断）：这一轮整个从对话里去掉，提问也不留——用户喊唤醒词打断还没开口的回答，
  多半是说错了、识别错了或不想问了，留着没回答的提问，模型下一轮常会回头去答它；
  这一轮已经执行过工具（比如调了音量）时例外，提问和工具记录都留着，回复记"……"，让模型知道发生过什么；
  Claude Code、Grok Bot 也例外（提问留着、回复记"……"），它们被打断后还会在后台接着做。

打断时立刻改对话（新问题可能在旧的一轮结束前就发给模型了），chat() 结束（finish_turn）时再按同样的结果改一遍，
收拾打断前已经写进去的部分；打断之后这一轮不再往对话里写回复（put），免得旧的一轮在新问题后面补上整段回复。
只截当前这一代（turn_gen）的轮次：新问题已经开始、chat() 还没接手时来的打断，conn.sentence_id 还是上一轮的，不能去截它。

只对经过对话记录的模型有效。Claude Code、Grok Bot 的上下文在它们自己的会话里，管不到。
"""

import math
import threading
import time

from core.utils import turn_gen
from core.utils.dialogue import Message

FRAME_MS = 60
KEEP_TURNS = 5
CUT_MARK = "……"
PUNCT = set("，。！？；：、,.!?;:…")

_lock = threading.Lock()


def _turns(conn) -> dict:
    turns = getattr(conn, "reply_turns", None)
    if turns is None:
        turns = conn.reply_turns = {}
    return turns


def note_turn(conn, sentence_id, user_msg, dialogue=None) -> None:
    """chat() 开始一轮：记下这轮用户的那句话（对话里找这一轮从它开始）。"""
    with _lock:
        turns = _turns(conn)
        turns[sentence_id] = {
            "user": user_msg,
            "dialogue": dialogue if dialogue is not None else getattr(conn, "dialogue", None),
            "done": False,
            "cut": None,
            "has_tools": False,
        }
        for old in list(turns)[:-KEEP_TURNS]:
            del turns[old]


def drop_empty_turn(conn, sentence_id) -> None:
    """工具全部返回 Action.NONE 且无文本回复时，仅移除本轮自己的提问消息，绝不误删并发新轮次。"""
    with _lock:
        turn = _turns(conn).get(sentence_id)
        if turn is None:
            dlg = getattr(conn, "_active_turn_dlg", None) or getattr(conn, "dialogue", None)
            msgs = getattr(dlg, "dialogue", None)
            if isinstance(msgs, list) and msgs and msgs[-1].role == "user":
                del msgs[-1]
            return
        turn["has_tools"] = False
        turn["drop"] = True
        turn["interrupted"] = True
        dlg = turn.get("dialogue") or getattr(conn, "dialogue", None)
        msgs = getattr(dlg, "dialogue", None)
        u_msg = turn.get("user")
        if isinstance(msgs, list) and u_msg is not None:
            idx = next((i for i, m in enumerate(msgs) if m is u_msg), None)
            if idx is not None and not any(m.role == "tool" or m.tool_calls for m in msgs[idx + 1:] if m.role != "user"):
                del msgs[idx]


def note_tool_start(conn, sentence_id) -> None:
    """标记这一轮已经开始执行工具调用，防止音频开播前被打断时删掉提问并丢弃工具结果。"""
    with _lock:
        turn = _turns(conn).get(sentence_id)
        if turn is not None:
            turn["has_tools"] = True


def note_audio(conn, sentence_id, text, audios, last=False) -> None:
    """一段回复音频要发给设备了（text 不为空表示新的一句从这里开始，last 表示这轮的音频到此为止）。"""
    sid = sentence_id or conn.sentence_id
    st = getattr(conn, "reply_audio", None)
    if st is None or st["sid"] != sid:
        st = conn.reply_audio = {"sid": sid, "sentences": [], "total_ms": 0, "ended": False}
    st["ended"] = st["ended"] or last
    if text:
        st["sentences"].append([st["total_ms"], str(text)])
    if audios:
        st["total_ms"] += FRAME_MS * (1 if isinstance(audios, (bytes, bytearray)) else len(audios))


def estimate_played_ms(conn) -> float:
    """设备没报告时：这轮已发出的音频减去估算的设备缓冲。"""
    fc = getattr(conn, "audio_flow_control", None) or {}
    if fc.get("sentence_id") != conn.sentence_id:
        return 0.0
    ahead = max(fc.get("play_end", 0) - time.monotonic(), 0) * 1000
    return max(fc.get("packet_count", 0) * FRAME_MS - ahead, 0.0)


def heard_text(conn, played_ms, sentence_id=None):
    """这一轮已经播出去的文字和整轮有没有播完：(text, complete)。

    后面的句子常常还没合成出来：已发出的都播完了也不算播完，要这轮的音频发到了最后（ended）。"""
    target_sid = sentence_id or conn.sentence_id
    st = getattr(conn, "reply_audio", None)
    if st is None or st["sid"] != target_sid:
        return "", False
    sentences, total = st["sentences"], st["total_ms"]
    parts = []
    for i, (start, text) in enumerate(sentences):
        end = sentences[i + 1][0] if i + 1 < len(sentences) else total
        if played_ms >= end:
            parts.append(text)
            continue
        if played_ms > start and end > start:
            n = int(len(text) * (played_ms - start) / (end - start))
            if n > 0:
                parts.append(text[:n])
        return _join(parts), False
    return _join(parts), st["ended"]


def _join(parts) -> str:
    # 合成时每句去掉了句末标点，拼回去时补一个逗号
    out = ""
    for p in parts:
        out += ("" if not out or out[-1] in PUNCT else "，") + p
    return out


def cut(conn, played_ms=None, sentence_id=None) -> None:
    """设备打断了这一轮：上下文里这轮的回复只留播出去的部分。"""
    sid = sentence_id or conn.sentence_id
    if sentence_id is None and turn_gen.stale(conn, sentence_id=sid):
        return

    def _fallback_played() -> float:
        if sentence_id is not None and sentence_id != conn.sentence_id:
            return 0.0
        return estimate_played_ms(conn)

    try:
        if played_ms is None or isinstance(played_ms, bool):
            played = _fallback_played()
        else:
            played = float(played_ms)
            if not math.isfinite(played) or played < 0:
                played = _fallback_played()
    except (TypeError, ValueError):
        played = _fallback_played()
    heard, complete = heard_text(conn, played, sentence_id=sid)
    if complete:
        return
    # Claude Code、Grok Bot（有 AGENT_LABEL）的上下文在它们自己的会话里，被打断后还会在后台接着做、
    # 做完进待汇报：这里的记录只用来显示，提问留着，回复记"……"
    drop = not heard and not getattr(getattr(conn, "llm", None), "AGENT_LABEL", None)
    heard = heard + CUT_MARK if heard else CUT_MARK
    if getattr(conn, "logger", None):
        conn.logger.bind(tag=__name__).info(
            f"回复被打断：已播 {played / 1000:.1f}s，" + ("还没开口，这一轮不进上下文" if drop else f"上下文保留 {len(heard)} 字"))
    with _lock:
        turn = _turns(conn).get(sid)
        if turn is None:
            return
        turn["cut"], turn["interrupted"], turn["drop"] = heard, True, drop
        _apply(conn, turn)
        stored = turn["done"]
    if stored:
        # 这一轮已经存进 data/chat.db（chat() 结束时），改写（或整轮去掉）后同步过去；
        # 还没结束的这一轮等 chat() 结束时一起存，去掉的就不会存库
        from core.agent import chat_history

        chat_history.sync(conn, turn.get("dialogue"))


def can_store(conn, sentence_id) -> bool:
    """这一轮的回复还能不能写进对话（被打断后不能，由 cut/finish_turn 写播出去的部分）。"""
    with _lock:
        turn = _turns(conn).get(sentence_id)
        return turn is None or not turn.get("interrupted")


def put(conn, sentence_id, message, reply=True) -> bool:
    """往对话里写这一轮的一条消息；和 cut 互斥，不会在改完对话之后又补进来。
    reply：助手的回复（被打断后不写）；否则是工具调用和结果（整轮被去掉后才不写）。
    被打断后才回来的工具调用和结果插回这一轮里、截断的回复前面：后面可能已经有新问题了，
    而且工具结果必须紧跟着它的调用，否则模型接口会报错。"""
    with _lock:
        turn = _turns(conn).get(sentence_id)
        if turn is not None and (turn.get("drop") or (reply and turn.get("interrupted"))):
            return False
        dlg = (turn.get("dialogue") if turn is not None else None) or conn.dialogue
        span = _span(conn, turn) if turn is not None and turn.get("interrupted") else None
        if span is None:
            if turn is not None and turn.get("interrupted"):
                return False
            msgs = getattr(dlg, "dialogue", None)
            t_span = _span(conn, turn) if turn is not None else None
            min_idx = (t_span[0] + 1) if t_span is not None else 1
            if not reply and getattr(message, "tool_calls", None) is not None:
                if isinstance(msgs, list) and len(msgs) > min_idx and _is_reply(msgs[-1]):
                    prev_m = msgs.pop()
                    if not message.content and prev_m.content:
                        message.content = prev_m.content
            elif reply and getattr(message, "tool_calls", None) is None:
                if isinstance(msgs, list) and len(msgs) > min_idx and _is_reply(msgs[-1]):
                    prev_txt = msgs[-1].content or ""
                    new_txt = message.content or ""
                    if new_txt and new_txt not in prev_txt:
                        sep = "" if (not prev_txt or prev_txt[-1] in "。！？!?~～…\n ") else " "
                        msgs[-1].content = f"{prev_txt}{sep}{new_txt}"
                    return True
            dlg.put(message)
            return True
        messages = dlg.dialogue
        start, pos = span
        while pos - 1 > start and _is_reply(messages[pos - 1]):
            pos -= 1
        messages.insert(pos, message)
        return True


def _is_reply(m) -> bool:
    return m.role == "assistant" and m.tool_calls is None


def _span(conn, turn):
    """这一轮在对话里的范围 [这轮的提问, 下一个提问)；提问已经不在对话里时 None。"""
    dlg = turn.get("dialogue") or conn.dialogue
    messages = getattr(dlg, "dialogue", None)
    if not isinstance(messages, list):
        return None
    start = next((i for i, m in enumerate(messages) if m is turn["user"]), None)
    if start is None:
        return None
    end = next(
        (
            i for i in range(start + 1, len(messages))
            if messages[i].role == "user"
            and not (isinstance(messages[i].content, str) and messages[i].content.startswith("[系统提示]"))
        ),
        len(messages),
    )
    return start, end


def finish_turn(conn, sentence_id) -> None:
    """chat() 这一轮结束了（回复都已写进对话）。"""
    with _lock:
        turn = _turns(conn).get(sentence_id)
        if turn is None:
            return
        turn["done"] = True
        if turn["cut"] is not None:
            _apply(conn, turn)


def _apply(conn, turn) -> None:
    """按打断结果改对话；可以重复调用（打断时一次，chat() 结束时再一次），结果一样。"""
    span = _span(conn, turn)
    if span is None:
        return
    dlg = turn.get("dialogue") or conn.dialogue
    messages = dlg.dialogue
    start, end = span
    if turn.get("drop"):
        if not turn.get("has_tools") and not any(m.role == "tool" or m.tool_calls for m in messages[start + 1:end]):
            del messages[start:end]
            return
        turn["drop"] = False   # 已经调过工具：整轮留着，工具结果也照常记（拆开调用和结果接口会报错）
    # 这一轮只留一条回复，放在最后（工具调用和结果之后）
    replies = [m for m in messages[start + 1:end] if _is_reply(m)]
    keep = replies[-1] if replies else Message(role="assistant", content=turn["cut"])
    for m in replies:
        messages.remove(m)
    keep.content = turn["cut"]
    messages.insert(end - len(replies), keep)
