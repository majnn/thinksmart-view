"""设备端MCP工具执行器"""

from typing import Dict, Any, TYPE_CHECKING

if TYPE_CHECKING:
    from core.connection import ConnectionHandler
from ..base import ToolType, ToolDefinition, ToolExecutor
from plugins_func.register import Action, ActionResponse
from .mcp_handler import call_mcp_tool


class DeviceMCPExecutor(ToolExecutor):
    """设备端MCP工具执行器"""

    def __init__(self, conn):
        self.conn = conn

    async def execute(
        self, conn: "ConnectionHandler", tool_name: str, arguments: Dict[str, Any]
    ) -> ActionResponse:
        """执行设备端MCP工具"""
        if not hasattr(conn, "mcp_client") or not conn.mcp_client:
            return ActionResponse(
                action=Action.ERROR,
                response="设备端MCP客户端未初始化",
            )

        if not await conn.mcp_client.is_ready():
            return ActionResponse(
                action=Action.ERROR,
                response="设备端MCP客户端未准备就绪",
            )

        try:
            # 转换参数为JSON字符串
            import json

            args_str = json.dumps(arguments) if arguments else "{}"

            # 调用设备端MCP工具
            timeout_s = int((getattr(conn, "config", None) or {}).get("tool_call_timeout", 30) or 30)
            result = await call_mcp_tool(conn, conn.mcp_client, tool_name, args_str, timeout=timeout_s)

            resultJson = None
            if isinstance(result, str):
                try:
                    resultJson = json.loads(result)
                except Exception as e:
                    pass

            # 视觉大模型或显式带 action 的工具不经过二次LLM处理
            if (
                resultJson is not None
                and isinstance(resultJson, dict)
                and isinstance(resultJson.get("action"), str)
                and resultJson["action"] in Action.__members__
            ):
                return ActionResponse(
                    action=Action[resultJson["action"]],
                    result=resultJson.get("result"),
                    response=resultJson.get("response", ""),
                )

            fast_spoken = self._fast_deterministic_reply(tool_name, arguments or {}, resultJson, result, conn=conn)
            if fast_spoken:
                return ActionResponse(
                    action=Action.RECORD,
                    result=str(result),
                    response=fast_spoken,
                )

            return ActionResponse(action=Action.REQLLM, result=str(result))

        except ValueError as e:
            return ActionResponse(action=Action.NOTFOUND, response=str(e))
        except Exception as e:
            return ActionResponse(action=Action.ERROR, response=str(e))

    _COMPOUND_OR_QUESTION_MARKERS = (
        "顺便", "还有", "然后", "并且", "同时", "以及", "接着", "另外",
        "吗", "呢", "几", "什么", "怎么", "为什么", "多少", "哪", "谁",
        "?", "？", "，", ",", "；", ";",
    )

    @classmethod
    def _is_single_control_utterance(cls, conn: Any) -> bool:
        if conn is None:
            return True
        if int(getattr(conn, "_current_turn_tool_count", 1) or 1) > 1:
            return False
        q = str(getattr(conn, "_current_turn_query", "") or "").strip()
        if not q:
            return True
        q_clean = q.rstrip("。！! ")
        if len(q_clean) > 20:
            return False
        if any(m in q_clean for m in cls._COMPOUND_OR_QUESTION_MARKERS):
            return False
        return True

    @classmethod
    def _fast_deterministic_reply(
        cls, tool_name: str, arguments: Dict[str, Any], result_json: Any, raw_result: Any, conn: Any = None
    ) -> str:
        """纯本机单意图确定性控制（切页面/调亮度/调音量/晚安息屏）直接播报确认并记入历史，省去二次全量 LLM 往返；
        若用户同一句包含复合指令或提问（如“把音量调到15，顺便告诉我今天农历几号”），交回 LLM 统一作答防吞后半句。"""
        if not cls._is_single_control_utterance(conn):
            return ""
        tn = str(tool_name or "").replace(".", "_")
        if not isinstance(result_json, dict) or not result_json.get("success"):
            return ""
        if tn == "self_screen_navigate":
            pg = str(result_json.get("page") or arguments.get("page") or "home")
            if pg == "home":
                return "好的，已回到主页。"
            lbl = str(result_json.get("label") or "").replace("（主界面）", "").strip()
            return f"好的，已打开{lbl}。" if lbl else "好的，已切换页面。"
        if tn == "self_audio_speaker_set_volume":
            vol = result_json.get("volume")
            if isinstance(vol, (int, float)) and not isinstance(vol, bool):
                return f"好的，音量已调到百分之{int(round(vol))}。"
        if tn in ("self_screen_set_brightness", "self_screen_display"):
            pwr = str(arguments.get("power") or "").strip().lower()
            if pwr in ("off", "sleep", "blank", "0", "false", "关", "关闭", "息屏", "黑屏", "休眠"):
                return "好的，马上息屏休息。"
            if isinstance(result_json.get("level"), (int, float)) and arguments.get("theme") is None and arguments.get("auto_brightness") is None:
                return f"好的，屏幕亮度已调到百分之{int(round(result_json['level']))}。"
            msg = str(result_json.get("message") or "").split("（")[0].strip("；。 ")
            if msg and len(msg) <= 28:
                return f"好的，{msg}。"
        return ""

    def get_tools(self) -> Dict[str, ToolDefinition]:
        """获取所有设备端MCP工具"""
        if not hasattr(self.conn, "mcp_client") or not self.conn.mcp_client:
            return {}

        tools = {}
        mcp_tools = self.conn.mcp_client.get_available_tools()

        for tool in mcp_tools:
            func_def = tool.get("function", {})
            tool_name = func_def.get("name", "")

            if tool_name:
                tools[tool_name] = ToolDefinition(
                    name=tool_name, description=tool, tool_type=ToolType.DEVICE_MCP
                )

        return tools

    def has_tool(self, tool_name: str) -> bool:
        """检查是否有指定的设备端MCP工具"""
        if not hasattr(self.conn, "mcp_client") or not self.conn.mcp_client:
            return False

        return self.conn.mcp_client.has_tool(tool_name)
