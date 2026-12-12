import json
import uuid
import asyncio
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from core.connection import ConnectionHandler
from core.utils.dialogue import Message
from core.providers.tts.dto.dto import ContentType
from core.handle.helloHandle import checkWakeupWords
from plugins_func.register import Action, ActionResponse
from core.handle.sendAudioHandle import send_stt_message, send_tts_message
from core.utils.util import remove_punctuation_and_length
from core.providers.tts.dto.dto import TTSMessageDTO, SentenceType

TAG = __name__


async def handle_user_intent(conn: "ConnectionHandler", text):
    # 预处理输入文本，处理可能的JSON格式
    try:
        if text.strip().startswith("{") and text.strip().endswith("}"):
            parsed_data = json.loads(text)
            if isinstance(parsed_data, dict) and isinstance(parsed_data.get("content"), str):
                text = parsed_data["content"]  # 提取content用于意图分析
                raw_spk = parsed_data.get("speaker")
                conn.current_speaker = raw_spk.strip() if isinstance(raw_spk, str) and raw_spk.strip() else None
    except (json.JSONDecodeError, TypeError):
        pass

    # 检查是否有明确的退出命令
    _, filtered_text = remove_punctuation_and_length(text)
    if await check_direct_exit(conn, filtered_text):
        return True

    # 检查是否是唤醒词
    if await checkWakeupWords(conn, filtered_text):
        return True

    if conn.intent_type == "function_call":
        # 使用支持function calling的聊天方法,不再进行意图分析
        return False
    # 使用LLM进行意图分析
    intent_result = await analyze_intent_with_llm(conn, text)
    if not intent_result:
        return False
    # 会话开始时生成sentence_id
    conn.sentence_id = str(uuid.uuid4().hex)
    # 处理各种意图
    return await process_intent_result(conn, intent_result, text)


async def check_direct_exit(conn: "ConnectionHandler", text):
    """检查是否有明确的退出命令"""
    _, text = remove_punctuation_and_length(text)
    if not text:
        return False
    raw_cmds = tuple(conn.cmd_exit or ())
    cached = getattr(conn, "_cmd_exit_norm_cache", None)
    if cached is not None and cached[0] == raw_cmds:
        norm_set = cached[1]
    else:
        norm_set = frozenset(
            cmd for cmd in (remove_punctuation_and_length(str(r or ""))[1] for r in raw_cmds) if cmd
        )
        try:
            conn._cmd_exit_norm_cache = (raw_cmds, norm_set)
        except Exception:
            pass
    if text in norm_set:
        conn.logger.bind(tag=TAG).info(f"识别到明确的退出命令: {len(text or '')} 字")
        conn.client_abort = False
        conn.sentence_id = str(uuid.uuid4().hex)
        await send_stt_message(conn, text)
        await send_tts_message(conn, "stop", None)
        await conn.close()
        return True
    return False


async def analyze_intent_with_llm(conn: "ConnectionHandler", text):
    """使用LLM分析用户意图"""
    if not hasattr(conn, "intent") or not conn.intent:
        conn.logger.bind(tag=TAG).warning("意图识别服务未初始化")
        return None

    # 对话历史记录
    dialogue = conn.dialogue
    try:
        intent_result = await conn.intent.detect_intent(conn, dialogue.dialogue, text)
        return intent_result
    except Exception as e:
        conn.logger.bind(tag=TAG).error(f"意图识别失败: {type(e).__name__}")

    return None


async def process_intent_result(
    conn: "ConnectionHandler", intent_result, original_text
):
    """处理意图识别结果"""
    try:
        # 尝试将结果解析为JSON
        intent_data = json.loads(intent_result)
        if not isinstance(intent_data, dict):
            return False

        # 检查是否有function_call
        if isinstance(intent_data.get("function_call"), dict):
            # 直接从意图识别获取了function_call
            conn.logger.bind(tag=TAG).debug(
                f"检测到function_call格式的意图结果: {intent_data['function_call']['name']}"
            )
            function_name = intent_data["function_call"]["name"]
            if function_name == "continue_chat":
                return False

            if function_name == "result_for_context":
                from core.utils import turn_gen
                sid = str(uuid.uuid4().hex)
                conn.sentence_id = sid
                gen = turn_gen.current(conn)
                conn.client_abort = False
                await send_stt_message(conn, original_text)
                if conn.client_abort or turn_gen.stale(conn, gen):
                    conn.clearSpeakStatus()
                    await send_tts_message(conn, "stop", None)
                    return True

                def process_context_result():
                    if conn.client_abort or conn.sentence_id != sid or turn_gen.stale(conn, gen):
                        return

                    from core.utils.current_time import get_current_time_info

                    current_time, today_date, today_weekday, lunar_date = (
                        get_current_time_info()
                    )

                    # 构建带上下文的基础提示
                    context_prompt = f"""当前时间：{current_time}
                                        今天日期：{today_date} ({today_weekday})
                                        今天农历：{lunar_date}

                                        请根据以上信息回答用户的问题：{original_text}"""

                    # 使用异步调用避免阻塞事件循环，影响其他设备的音频播放
                    reply_future = None
                    try:
                        reply_future = asyncio.run_coroutine_threadsafe(
                            conn.intent.replyResult(context_prompt, original_text),
                            conn.loop,
                        )
                        response = reply_future.result(
                            timeout=int(conn.config.get("tool_call_timeout", 30))
                        )
                    except Exception as e:
                        if reply_future is not None:
                            reply_future.cancel()
                        conn.logger.bind(tag=TAG).error(f"LLM生成回复失败: {type(e).__name__}")
                        response = None
                    if conn.client_abort or conn.sentence_id != sid or turn_gen.stale(conn, gen):
                        return
                    if response:
                        conn.dialogue.put(Message(role="user", content=original_text))
                        speak_txt(conn, response, sentence_id=sid)
                        from core.agent import chat_history
                        chat_history.sync(conn)
                    elif getattr(conn, "loop", None) and conn.loop.is_running():
                        asyncio.run_coroutine_threadsafe(send_tts_message(conn, "stop", None), conn.loop)

                ex = getattr(conn, "executor", None)
                if ex and not (getattr(conn, "stop_event", None) and conn.stop_event.is_set()):
                    ex.submit(process_context_result)
                return True

            function_args = {}
            if "arguments" in intent_data["function_call"]:
                function_args = intent_data["function_call"]["arguments"]
                if function_args is None:
                    function_args = {}
            # 确保参数是字符串格式的JSON
            if isinstance(function_args, dict):
                function_args = json.dumps(function_args)

            function_call_data = {
                "name": function_name,
                "id": str(uuid.uuid4().hex),
                "arguments": function_args,
            }

            # 准备工具调用参数（先校验JSON格式，再向客户端发STT与TTS状态）
            tool_input = {}
            if function_args:
                if isinstance(function_args, str):
                    tool_input = json.loads(function_args) if function_args else {}
                elif isinstance(function_args, dict):
                    tool_input = function_args

            from core.utils import turn_gen
            sid = str(uuid.uuid4().hex)
            conn.sentence_id = sid
            gen = turn_gen.current(conn)
            conn.client_abort = False
            await send_stt_message(conn, original_text)
            if conn.client_abort or turn_gen.stale(conn, gen):
                conn.clearSpeakStatus()
                await send_tts_message(conn, "stop", None)
                return True

            # 使用executor执行函数调用和结果处理
            def process_function_call():
                if conn.client_abort or conn.sentence_id != sid or turn_gen.stale(conn, gen):
                    return

                # 工具调用超时时间
                tool_call_timeout = int(conn.config.get("tool_call_timeout", 30))
                # 使用统一工具处理器处理所有工具调用
                call_future = None
                try:
                    call_future = asyncio.run_coroutine_threadsafe(
                        conn.func_handler.handle_llm_function_call(
                            conn, function_call_data
                        ),
                        conn.loop,
                    )
                    result = call_future.result(timeout=tool_call_timeout)
                except Exception as e:
                    if call_future is not None:
                        call_future.cancel()
                    conn.logger.bind(tag=TAG).error(f"工具调用失败: {type(e).__name__}")
                    result = ActionResponse(
                        action=Action.ERROR, result="工具调用超时，请一会再试下哈", response="工具调用超时，请一会再试下哈"
                    )

                if conn.client_abort or conn.sentence_id != sid or turn_gen.stale(conn, gen):
                    return

                spoke = False
                # 处理工具调用结果
                if result:
                    if result.action == Action.RESPONSE:  # 直接回复前端
                        text = result.response
                        if text:
                            conn.dialogue.put(Message(role="user", content=original_text))
                            speak_txt(conn, text, sentence_id=sid)
                            spoke = True
                    elif result.action == Action.REQLLM:  # 调用函数后再请求llm生成回复
                        text = result.result
                        # 使用异步调用避免阻塞事件循环，影响其他设备的音频播放
                        reply_future = None
                        try:
                            reply_future = asyncio.run_coroutine_threadsafe(
                                conn.intent.replyResult(text, original_text),
                                conn.loop,
                            )
                            llm_result = reply_future.result(timeout=tool_call_timeout)
                        except Exception as e:
                            if reply_future is not None:
                                reply_future.cancel()
                            conn.logger.bind(tag=TAG).error(f"LLM生成回复失败: {type(e).__name__}")
                            llm_result = text
                        if llm_result is None:
                            llm_result = text
                        if conn.client_abort or conn.sentence_id != sid or turn_gen.stale(conn, gen):
                            return
                        if llm_result:
                            conn.dialogue.put(Message(role="user", content=original_text))
                            speak_txt(conn, llm_result, sentence_id=sid)
                            spoke = True
                    elif (
                        result.action == Action.NOTFOUND
                        or result.action == Action.ERROR
                    ):
                        text = result.response if result.response else result.result
                        if text:
                            conn.dialogue.put(Message(role="user", content=original_text))
                            speak_txt(conn, text, sentence_id=sid)
                            spoke = True
                    elif function_name != "play_music":
                        # For backward compatibility with original code
                        text = result.response
                        if text is None:
                            text = result.result
                        if text:
                            conn.dialogue.put(Message(role="user", content=original_text))
                            speak_txt(conn, text, sentence_id=sid)
                            spoke = True
                if spoke:
                    from core.agent import chat_history
                    chat_history.sync(conn)
                elif not conn.client_abort and conn.sentence_id == sid and getattr(conn, "loop", None) and conn.loop.is_running():
                    asyncio.run_coroutine_threadsafe(send_tts_message(conn, "stop", None), conn.loop)

            # 将函数执行放在线程池中
            ex = getattr(conn, "executor", None)
            if ex and not (getattr(conn, "stop_event", None) and conn.stop_event.is_set()):
                ex.submit(process_function_call)
            return True
        return False
    except (json.JSONDecodeError, TypeError, KeyError) as e:
        conn.logger.bind(tag=TAG).error(f"处理意图结果时出错: {type(e).__name__}")
        return False


def speak_txt(conn: "ConnectionHandler", text, record_dialogue: bool = True, sentence_id: str = None):
    if not getattr(conn, "tts", None):
        return
    sid = sentence_id or conn.sentence_id
    if getattr(conn, "client_abort", False) or sid != conn.sentence_id:
        return
    # 记录文本到 sentence_id 映射
    conn.tts.store_tts_text(sid, text)

    conn.tts.tts_text_queue.put(
        TTSMessageDTO(
            sentence_id=sid,
            sentence_type=SentenceType.FIRST,
            content_type=ContentType.ACTION,
        )
    )
    conn.tts.tts_one_sentence(conn, ContentType.TEXT, content_detail=text, sentence_id=sid)
    conn.tts.tts_text_queue.put(
        TTSMessageDTO(
            sentence_id=sid,
            sentence_type=SentenceType.LAST,
            content_type=ContentType.ACTION,
        )
    )
    if record_dialogue and getattr(conn, "dialogue", None) is not None:
        conn.dialogue.put(Message(role="assistant", content=text))
