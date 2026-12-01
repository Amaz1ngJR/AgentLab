"""Read model request metrics for a specified local session."""
import json

from app.tools.registry import Tool


def make_request_stats_tool(storage, session_id: str) -> Tool:
    def read(args: dict) -> str:
        target = args.get("session_id", session_id).removeprefix("#").lower()
        requests = storage.list_request_stats(target, args.get("limit", 15))
        return json.dumps({"session_id": target, "requests": requests}, ensure_ascii=False, separators=(",", ":"))

    return Tool(
        name="read_request_stats",
        description=(
            "按用户提供的会话 ID 查询本机模型请求审计，省略 ID 时查询当前会话。用于排查缓存命中率、请求失败和传输切换。"
            "按请求从新到旧返回用量和前缀统计；cached_tokens 为 null 表示未知，为 0 表示明确未命中。"
            "直接用此工具查询，无需委派或读取 SQLite 文件。"
        ),
        input_schema={"type": "object", "properties": {
            "session_id": {"type": "string", "pattern": "^#?[a-fA-F0-9]{8}$"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 30},
        }, "additionalProperties": False},
        executor=read, risk="read", target_type="session", scope="session", origin="builtin",
    )
