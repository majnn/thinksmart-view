"""服务端插件工具执行器"""

import asyncio
import copy
import inspect
import logging
from typing import Dict, Any, TYPE_CHECKING

if TYPE_CHECKING:
    from core.connection import ConnectionHandler
from ..base import ToolType, ToolDefinition, ToolExecutor
from plugins_func.register import all_function_registry, module_func_map, Action, ActionResponse


class ServerPluginExecutor(ToolExecutor):
    """服务端插件工具执行器"""

    def __init__(self, conn: "ConnectionHandler"):
        self.conn = conn
        self.config = conn.config

    async def execute(
        self, conn: "ConnectionHandler", tool_name: str, arguments: Dict[str, Any]
    ) -> ActionResponse:
        """执行服务端插件工具"""
        func_item = all_function_registry.get(tool_name)
        if not func_item:
            return ActionResponse(
                action=Action.NOTFOUND, response=f"插件函数 {tool_name} 不存在"
            )

        try:
            call_args = arguments
            if isinstance(arguments, dict):
                try:
                    meta = getattr(func_item, "_sig_meta", None)
                    if meta is None or meta[0] is not func_item.func:
                        sig = inspect.signature(func_item.func)
                        has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
                        meta = (func_item.func, has_varkw, frozenset(sig.parameters.keys()))
                        try:
                            func_item._sig_meta = meta
                        except Exception:
                            pass
                    if not meta[1]:
                        allowed_k = meta[2]
                        call_args = {k: v for k, v in arguments.items() if k in allowed_k}
                except (ValueError, TypeError):
                    call_args = arguments

            # 根据工具类型决定如何调用
            if hasattr(func_item, "type"):
                func_type = func_item.type
                if func_type.code in [3, 4, 5] and isinstance(call_args, dict) and "conn" in call_args:
                    call_args = {k: v for k, v in call_args.items() if k != "conn"}
                if func_type.code in [4, 5]:  # SYSTEM_CTL, IOT_CTL (需要conn参数)
                    result = func_item.func(conn, **call_args)
                elif func_type.code == 2:  # WAIT
                    if inspect.iscoroutinefunction(func_item.func):
                        result = func_item.func(**call_args)
                    else:
                        result = await asyncio.to_thread(func_item.func, **call_args)
                elif func_type.code == 3:  # CHANGE_SYS_PROMPT
                    result = func_item.func(conn, **call_args)
                else:
                    result = func_item.func(**call_args)
            else:
                # 默认不传conn参数
                result = func_item.func(**call_args)

            # 兼容 async def 工具函数
            if asyncio.iscoroutine(result):
                result = await result

            return result

        except Exception as e:
            logging.getLogger(__name__).exception("插件工具 %s 执行失败: %s", tool_name, e)
            return ActionResponse(
                action=Action.ERROR,
                response="工具执行出错，请稍后再试",
            )

    def _expand_plugin_names(self, config_functions):
        """将模块级别的插件名展开为具体函数名。

        在一个 function 文件中可能注册多个 @register_function，
        配置中如果使用的是模块名（文件名），需要展开为具体的函数名列表。
        """
        if not isinstance(config_functions, list):
            try:
                config_functions = list(config_functions)
            except TypeError:
                return []

        expanded = []
        for name in config_functions:
            if name in module_func_map:
                # 模块名，展开为该模块下所有注册函数名
                expanded.extend(module_func_map[name])
            elif name in all_function_registry:
                # 精确匹配函数名，直接保留
                expanded.append(name)
            else:
                # 未知名称，保留原值（可能是 MCP 或其他工具）
                expanded.append(name)
        return expanded

    def _get_plugin_description(self, func_name):
        """获取插件函数的描述，优先精确匹配函数名，其次匹配模块名。"""
        raw_plugins = self.config.get("plugins") if isinstance(self.config, dict) else None
        plugins = raw_plugins if isinstance(raw_plugins, dict) else {}
        # 精确匹配函数名
        if func_name in plugins and isinstance(plugins[func_name], dict):
            desc = plugins[func_name].get("description", "")
            return desc if isinstance(desc, str) else ""
        # 通过 module_func_map 反向查找模块名
        for module_name, func_names in module_func_map.items():
            if func_name in func_names and module_name in plugins and isinstance(plugins[module_name], dict):
                desc = plugins[module_name].get("description", "")
                return desc if isinstance(desc, str) else ""
        return ""

    def get_tools(self) -> Dict[str, ToolDefinition]:
        """获取所有注册的服务端插件工具"""
        tools = {}

        # 获取必要的函数
        necessary_functions = ["handle_exit_intent", "get_lunar"]

        # 获取配置中的函数
        sel_intent = (self.config.get("selected_module") or {}).get("Intent") or "function_call"
        intent_entry = (self.config.get("Intent") or {}).get(sel_intent) or {}
        config_functions = intent_entry.get("functions", []) if isinstance(intent_entry, dict) else []

        # 将模块级别的插件名展开为具体函数名（兜底机制）
        config_functions = self._expand_plugin_names(config_functions)

        # 合并所有需要的函数（保持确定性顺序，避免跨轮次/重启打散工具前缀缓存）
        all_required_functions = list(dict.fromkeys(necessary_functions + config_functions))

        for func_name in all_required_functions:
            func_item = all_function_registry.get(func_name)
            if func_item:
                desc = copy.deepcopy(func_item.description)
                # 从函数注册中获取描述（支持模块名和函数名的双层查找）
                fun_description = self._get_plugin_description(func_name)
                if fun_description is not None and len(fun_description) > 0:
                    if "function" in desc and isinstance(desc["function"], dict):
                        desc["function"]["description"] = fun_description

                # 新闻插件：根据配置更新新闻源参数描述
                if func_name == "get_news_from_newsnow":
                    self._init_news_source_description(desc, func_name)

                tools[func_name] = ToolDefinition(
                    name=func_name,
                    description=desc,
                    tool_type=ToolType.SERVER_PLUGIN,
                )

        return tools

    def has_tool(self, tool_name: str) -> bool:
        """检查是否有指定的服务端插件工具"""
        return tool_name in all_function_registry

    def _init_news_source_description(self, desc_dict, func_name):
        """根据连接配置初始化新闻工具的参数描述"""
        raw_plugins = self.config.get("plugins") if isinstance(self.config, dict) else None
        plugins = raw_plugins if isinstance(raw_plugins, dict) else {}
        entry = plugins.get(func_name)
        raw_sources = entry.get("news_sources") if isinstance(entry, dict) else ""
        news_sources = raw_sources.strip() if isinstance(raw_sources, str) else ""
        if not news_sources:
            news_sources = "澎湃新闻;百度热搜;财联社"
        sources_str = news_sources.replace(";", "、")
        try:
            desc_dict["function"]["parameters"]["properties"]["source"][
                "description"
            ] = f"新闻源的标准中文名称，例如{sources_str}等。可选参数，如果不提供则使用默认新闻源"
        except (KeyError, TypeError):
            pass
