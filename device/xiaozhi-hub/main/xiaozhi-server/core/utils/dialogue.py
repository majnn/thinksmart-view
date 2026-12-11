import uuid
import re
from typing import List, Dict
from datetime import datetime

MEMORY_INTRO = "以下是和用户更早的聊天的摘要（那些聊天内容已经不在上下文里），需要时参考："
FEWSHOT_INTRO = "下面是调用工具的示例，只用来说明工具怎么用，不是和用户的真实对话；用户问聊过什么、让你做过什么时不要提这些示例："
_MEMORY_TAG_RE = re.compile(r"<memory>.*?</memory>", re.DOTALL)


def render_fewshot(messages) -> str:
    """[xiaozhi-hub] 工具调用示例（is_temporary）写成系统提示里的一段文字。
    当成对话轮次发的话，模型会当成用户真说过（问"我刚才让你做过什么"答"你让我讲故事、说了拜拜"）。"""
    lines, n = [], 0
    for m in messages:
        if m.role == "user":
            n += 1
            lines += [f"示例{n}", f"用户：{m.content}"]
        elif m.role == "assistant" and m.tool_calls:
            for tc in m.tool_calls:
                f = tc.get("function", {})
                lines.append(f"你：调用工具 {f.get('name')}，参数 {f.get('arguments')}")
        elif m.role == "tool":
            lines.append(f"工具返回：{m.content}")
        elif m.content:
            lines.append(f"你：{m.content}")
    return "<tool_call_examples>\n" + FEWSHOT_INTRO + "\n" + "\n".join(lines) + "\n</tool_call_examples>"


class Message:
    def __init__(
            self,
            role: str,
            content: str = None,
            uniq_id: str = None,
            tool_calls=None,
            tool_call_id=None,
            is_temporary=False,
    ):
        self.uniq_id = uniq_id if uniq_id is not None else str(uuid.uuid4())
        self.role = role
        self.content = content
        self.tool_calls = tool_calls
        self.tool_call_id = tool_call_id
        self.is_temporary = is_temporary  # 标记临时消息（如工具调用提醒）


class Dialogue:
    def __init__(self):
        self.dialogue: List[Message] = []
        # [xiaozhi-hub] 发给模型时只带最近一段：(最多条数, 约多少 token)，None 表示整份全发（chat_history.load 设置）
        self.window = None
        # 获取当前时间
        self.current_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    def put(self, message: Message):
        self.dialogue.append(message)

    def getMessages(self, m, dialogue):
        if m.tool_calls:
            msg_d = {"role": m.role, "tool_calls": m.tool_calls}
            if m.content:
                msg_d["content"] = m.content
            dialogue.append(msg_d)
        elif m.role == "tool":
            dialogue.append(
                {
                    "role": m.role,
                    "tool_call_id": (
                        str(uuid.uuid4()) if m.tool_call_id is None else m.tool_call_id
                    ),
                    "content": "" if m.content is None else m.content,
                }
            )
        else:
            dialogue.append({"role": m.role, "content": "" if m.content is None else m.content})

    def get_llm_dialogue(self) -> List[Dict[str, str]]:
        # 直接调用get_llm_dialogue_with_memory，传入None作为memory_str
        # 这样确保说话人功能在所有调用路径下都生效
        return self.get_llm_dialogue_with_memory(None, None)

    def update_system_message(self, new_content: str):
        """更新或添加系统消息"""
        # 查找第一个系统消息
        system_msg = next((msg for msg in self.dialogue if msg.role == "system"), None)
        if system_msg:
            system_msg.content = new_content
        else:
            self.put(Message(role="system", content=new_content))

    def _ensure_tool_calls_complete(self, messages: List[Message]) -> List[Message]:
        """
        确保所有 tool_calls 都有对应的 tool 响应
        修复被打断导致的悬空 tool_calls，防止大模型 API 报 400 错误
        """
        pending_tool_calls: List[str] = []
        result = []

        def _flush_pending():
            for missing_id in pending_tool_calls:
                result.append(Message(
                    role="tool",
                    content='{"status": "interrupted", "message": "动作已取消/被打断"}',
                    tool_call_id=missing_id,
                ))
            pending_tool_calls.clear()

        for msg in messages:
            if msg.role != "tool" and pending_tool_calls:
                _flush_pending()

            if msg.role == "assistant" and msg.tool_calls:
                norm_tcs = []
                changed_tc = False
                for tc in msg.tool_calls:
                    if isinstance(tc, dict):
                        tc_id = tc.get("id")
                        if not tc_id:
                            tc = dict(tc, id=str(uuid.uuid4()))
                            tc_id = tc["id"]
                            changed_tc = True
                        norm_tcs.append(tc)
                    else:
                        tc_id = getattr(tc, "id", None)
                        norm_tcs.append(tc)
                    if tc_id and tc_id not in pending_tool_calls:
                        pending_tool_calls.append(tc_id)
                if changed_tc:
                    msg = Message(
                        role=msg.role,
                        content=msg.content,
                        uniq_id=msg.uniq_id,
                        tool_calls=norm_tcs,
                        tool_call_id=msg.tool_call_id,
                        is_temporary=msg.is_temporary,
                    )
                result.append(msg)

            elif msg.role == "tool":
                if not msg.tool_call_id or msg.tool_call_id not in pending_tool_calls:
                    continue
                pending_tool_calls.remove(msg.tool_call_id)
                result.append(msg)

            else:
                result.append(msg)

        if pending_tool_calls:
            _flush_pending()

        return result

    def get_llm_dialogue_with_memory(
            self, memory_str: str = None, voiceprint_config: dict = None,
            current_speaker: str = None, inject_current_time: bool = False,
    ) -> List[Dict[str, str]]:
        # 构建对话
        dialogue = []
        has_sys_time_placeholder = False

        # 添加系统提示和记忆
        system_message = next(
            (msg for msg in self.dialogue if msg.role == "system"), None
        )

        if system_message:
            full_prompt = system_message.content
            has_sys_time_placeholder = "{{current_time}}" in full_prompt

            # 兼容自定义模板中的 {{current_time}}；默认模板不在 system 放分钟级时间以维持前缀 KV 缓存命中
            if has_sys_time_placeholder:
                full_prompt = full_prompt.replace(
                    "{{current_time}}", datetime.now().strftime("%H:%M")
                )

            # [xiaozhi-hub] 工具调用示例放在系统提示里（会话内不变，放在记忆前面）
            fewshot_messages = [m for m in self.dialogue if m.role != "system" and m.is_temporary]
            if fewshot_messages:
                fs_key = tuple((id(m), m.role, m.content) for m in fewshot_messages)
                fs_cache = getattr(self, "_fewshot_cache", None)
                if fs_cache is not None and fs_cache[0] == fs_key:
                    fs_txt = fs_cache[1]
                else:
                    fs_txt = render_fewshot(fewshot_messages)
                    self._fewshot_cache = (fs_key, fs_txt)
                full_prompt += "\n\n" + fs_txt

            # 填充记忆
            if memory_str is not None:
                if "<memory>" in full_prompt:
                    full_prompt = _MEMORY_TAG_RE.sub(
                        lambda _m: f"<memory>\n{memory_str}\n</memory>",
                        full_prompt,
                    )
                elif memory_str:
                    # [xiaozhi-hub] 本项目的提示词模板没有 <memory>：有记忆时追加在最后
                    full_prompt += f"\n\n<memory>\n{MEMORY_INTRO}\n{memory_str}\n</memory>"

            # 追加说话人信息
            try:
                current_speaker_name = (current_speaker or "").strip()
                # 仅在本轮注入了有效身份时才输出 speakers_info，避免列表里的名字每轮
                # 重复出现诱导模型反复称呼；后续轮不再注入身份，靠对话历史首轮保留
                if current_speaker_name and current_speaker_name != "未知说话人":
                    speakers = voiceprint_config.get("speakers", [])
                    speakers_info = "\n<speakers_info>"
                    speakers_info += f"\n当前说话人：{current_speaker_name}"
                    for speaker_str in speakers:
                        try:
                            parts = speaker_str.split(",", 2)
                            if len(parts) >= 2:
                                name = parts[1].strip()
                                description = (
                                    parts[2].strip() if len(parts) >= 3 else ""
                                )
                                speakers_info += f"\n- {name}：{description}"
                        except:
                            pass
                    speakers_info += "\n</speakers_info>"
                    full_prompt += speakers_info
            except:
                pass

            dialogue.append({"role": "system", "content": full_prompt})

        # 实际对话历史（few-shot 示例已写进系统提示，不当成对话轮次发）
        actual_messages = [m for m in self.dialogue if m.role != "system" and not m.is_temporary]
        if self.window:
            from core.agent.chat_history import select_window

            actual_messages = actual_messages[select_window(actual_messages, *self.window):]
        complete_actual = self._ensure_tool_calls_complete(actual_messages)
        for m in complete_actual:
            prev_len = len(dialogue)
            self.getMessages(m, dialogue)
            if (
                inject_current_time
                and system_message
                and not has_sys_time_placeholder
                and len(dialogue) > prev_len
                and m.role == "user"
            ):
                hm = getattr(m, "_turn_hm", None)
                if hm and isinstance(dialogue[-1].get("content"), str) and not dialogue[-1]["content"].startswith("[系统提示]"):
                    dialogue[-1] = {**dialogue[-1], "content": f"[{hm}] {dialogue[-1]['content']}"}

        return dialogue
