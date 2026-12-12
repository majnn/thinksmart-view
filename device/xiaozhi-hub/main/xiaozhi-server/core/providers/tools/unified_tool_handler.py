"""统一工具处理器"""

import json
from typing import Dict, List, Any, Optional
from config.logger import setup_logging
from plugins_func.loadplugins import auto_import_modules

from .base import ToolType
from plugins_func.register import Action, ActionResponse
from .unified_tool_manager import ToolManager
from .server_plugins import ServerPluginExecutor
from .server_mcp import ServerMCPExecutor
from .device_mcp import DeviceMCPExecutor
from core.handle.sendAudioHandle import send_display_message


class UnifiedToolHandler:
    """统一工具处理器"""

    def __init__(self, conn):
        self.conn = conn
        self.config = conn.config
        self.logger = setup_logging()

        # 创建工具管理器
        self.tool_manager = ToolManager(conn)

        # 创建各类执行器（已移除废弃的 ESP32 device_iot 与远端 mcp_endpoint）
        self.server_plugin_executor = ServerPluginExecutor(conn)
        self.server_mcp_executor = ServerMCPExecutor(conn)
        self.device_mcp_executor = DeviceMCPExecutor(conn)

        # 注册执行器
        self.tool_manager.register_executor(
            ToolType.SERVER_PLUGIN, self.server_plugin_executor
        )
        self.tool_manager.register_executor(
            ToolType.SERVER_MCP, self.server_mcp_executor
        )
        self.tool_manager.register_executor(
            ToolType.DEVICE_MCP, self.device_mcp_executor
        )

        # 初始化标志
        self.finish_init = False

    async def _initialize(self):
        """异步初始化"""
        try:
            # 自动导入插件模块
            auto_import_modules("plugins_func.functions")

            # 初始化服务端MCP
            await self.server_mcp_executor.initialize()
            self.tool_manager.refresh_tools()

            self.finish_init = True
            self.logger.debug("统一工具处理器初始化完成")

            # 输出当前支持的所有工具列表
            self.current_support_functions()

        except Exception as e:
            self.logger.error(f"统一工具处理器初始化失败: {e}")

    def get_functions(self) -> List[Dict[str, Any]]:
        """获取所有工具的函数描述（当设备原生 MCP 已提供 self.music.play 时自动去重隐藏 play_music）"""
        funcs = self.tool_manager.get_function_descriptions()
        tm_dict = getattr(self.tool_manager, "__dict__", {})
        can_memo = (
            funcs is tm_dict.get("_cached_function_descriptions")
            and "has_tool" not in tm_dict
        )
        if can_memo:
            memo = getattr(self, "_funcs_memo", None)
            if memo is not None and memo[0] is funcs:
                return memo[1]
        if self.tool_manager.has_tool("self_music_play") or self.tool_manager.has_tool("self.music.play"):
            out = [
                f for f in funcs
                if (f.get("function") or {}).get("name") != "play_music"
            ]
        else:
            out = funcs
        if can_memo:
            self._funcs_memo = (funcs, out)
        return out

    def current_support_functions(self) -> List[str]:
        """获取当前支持的函数名称列表"""
        func_names = self.tool_manager.get_supported_tool_names()
        if "self_music_play" in func_names or "self.music.play" in func_names:
            func_names = [n for n in func_names if n != "play_music"]
        self.logger.info(f"当前支持的函数列表: {func_names}")
        return func_names

    def upload_functions_desc(self):
        """刷新函数描述列表"""
        self.tool_manager.refresh_tools()
        self.logger.info("函数描述列表已刷新")

    def has_tool(self, tool_name: str) -> bool:
        """检查是否有指定工具"""
        return self.tool_manager.has_tool(tool_name)

    async def handle_llm_function_call(
        self, conn, function_call_data: Dict[str, Any]
    ) -> Optional[ActionResponse]:
        """处理LLM函数调用"""
        try:
            if not isinstance(function_call_data, dict):
                return ActionResponse(action=Action.ERROR, response="函数调用数据格式错误")
            # 处理多函数调用
            if "function_calls" in function_call_data and isinstance(function_call_data["function_calls"], list):
                responses = []
                for call in function_call_data["function_calls"]:
                    if not isinstance(call, dict) or not isinstance(call.get("name"), str) or not call["name"].strip():
                        continue
                    c_args = call.get("arguments", {})
                    if isinstance(c_args, str):
                        try:
                            c_args = json.loads(c_args) if c_args else {}
                        except json.JSONDecodeError:
                            self.logger.error(f"无法解析函数参数: {len(c_args or '')} 字")
                            responses.append(ActionResponse(action=Action.ERROR, response="无法解析函数参数"))
                            continue
                    elif c_args is None:
                        c_args = {}
                    if not isinstance(c_args, dict):
                        responses.append(ActionResponse(action=Action.ERROR, response="函数参数格式错误"))
                        continue
                    result = await self.tool_manager.execute_tool(call["name"].strip(), c_args)
                    responses.append(result)
                return self._combine_responses(responses)

            # 处理单函数调用
            function_name = function_call_data.get("name")
            if not isinstance(function_name, str) or not function_name.strip():
                return ActionResponse(action=Action.ERROR, response="缺少有效的函数名称")
            function_name = function_name.strip()
            arguments = function_call_data.get("arguments", {})

            # 如果arguments是字符串，尝试解析为JSON
            if isinstance(arguments, str):
                try:
                    arguments = json.loads(arguments) if arguments else {}
                except json.JSONDecodeError:
                    self.logger.error(f"无法解析函数参数: {len(arguments or '')} 字")
                    return ActionResponse(
                        action=Action.ERROR,
                        response="无法解析函数参数",
                    )
            elif arguments is None:
                arguments = {}
            if not isinstance(arguments, dict):
                self.logger.error(f"函数参数不是字典对象: {type(arguments).__name__}")
                return ActionResponse(
                    action=Action.ERROR,
                    response="函数参数格式错误",
                )

            self.logger.debug(f"调用函数: {function_name}")

            # 发送工具调用显示消息到设备
            try:
                await send_display_message(self.conn, f"% {function_name}")
            except Exception as e:
                self.logger.warning(f"发送工具调用显示消息失败: {type(e).__name__}")

            # 执行工具调用
            result = await self.tool_manager.execute_tool(function_name, arguments)
            return result

        except Exception as e:
            self.logger.error(f"处理function call错误: {type(e).__name__}")
            return ActionResponse(action=Action.ERROR, response=str(e))

    def _combine_responses(self, responses: List[ActionResponse]) -> ActionResponse:
        """合并多个函数调用的响应"""
        responses = [r for r in (responses or []) if r is not None]
        if not responses:
            return ActionResponse(action=Action.NONE, response="无响应")

        # 如果有任何错误，返回第一个错误
        for response in responses:
            if response.action == Action.ERROR:
                return response

        def _as_str(val) -> str:
            if isinstance(val, str):
                return val
            if isinstance(val, (dict, list)):
                return json.dumps(val, ensure_ascii=False)
            return str(val)

        # 合并所有成功的响应
        contents = []
        responses_text = []

        for response in responses:
            if response.result:
                contents.append(_as_str(response.result))
            if response.response:
                responses_text.append(_as_str(response.response))

        # 确定最终的动作类型
        final_action = Action.NONE if all(r.action == Action.NONE for r in responses) else Action.RESPONSE
        for response in responses:
            if response.action == Action.REQLLM:
                final_action = Action.REQLLM
                break

        return ActionResponse(
            action=final_action,
            result="; ".join(contents) if contents else None,
            response="; ".join(responses_text) if responses_text else None,
        )

    def get_tool_statistics(self) -> Dict[str, int]:
        """获取工具统计信息"""
        return self.tool_manager.get_tool_statistics()

    async def cleanup(self):
        """清理资源"""
        try:
            await self.server_mcp_executor.cleanup()
            self.logger.info("工具处理器清理完成")
        except Exception as e:
            self.logger.error(f"工具处理器清理失败: {e}")
