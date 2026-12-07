"""Persistent storage for MOSS Layout UI custom templates in ComfyUI's user directory.

Templates are saved as formatted UTF-8 JSON under ``<user_dir>/<user>/moss-layout-ui/templates.json``
so they survive port/browser changes and can be tracked with Git.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import weakref

from . import layout_schema

ROUTE_PATH = "/moss-layout-ui/templates"
TEMPLATE_SUBPATH = "moss-layout-ui/templates.json"
DEFAULT_USER_ID = "default"

_registered_servers: weakref.WeakSet = weakref.WeakSet()


class TemplateStoreError(ValueError):
    """Raised when the template library file or payload is invalid."""


def validate_templates(data) -> list[dict]:
    """Validate and normalize a custom template array."""
    if not isinstance(data, list):
        raise TemplateStoreError("模板库格式损坏（应为 JSON 数组），原数据已保留。")
    ids: set[str] = set()
    normalized: list[dict] = []
    for entry in data:
        if not isinstance(entry, dict):
            raise TemplateStoreError("模板库包含无效条目，原数据已保留。")
        entry_id = entry.get("id")
        name = entry.get("name")
        raw_layout = entry.get("layout")
        if (
            not isinstance(entry_id, str)
            or not entry_id.startswith("user-")
            or entry_id in ids
            or not isinstance(name, str)
            or not name.strip()
            or not isinstance(raw_layout, dict)
            or not isinstance(raw_layout.get("elements"), list)
        ):
            raise TemplateStoreError("模板库包含无效条目，原数据已保留。")
        try:
            layout = layout_schema.parse_layout(raw_layout)
        except ValueError as exc:
            raise TemplateStoreError(f"模板「{name.strip()}」布局无效：{exc}") from exc
        ids.add(entry_id)
        normalized.append({"id": entry_id, "name": name.strip(), "layout": layout})
    return normalized


def _safe_user_id(value) -> str:
    if not isinstance(value, str):
        return DEFAULT_USER_ID
    cleaned = value.strip()
    if not cleaned or cleaned in (".", "..") or "/" in cleaned or "\\" in cleaned:
        return DEFAULT_USER_ID
    return cleaned


def _get_user_directory() -> Path:
    try:
        import folder_paths  # type: ignore[import-not-found]
    except ImportError:
        return Path.cwd() / "user"
    getter = getattr(folder_paths, "get_user_directory", None)
    if callable(getter):
        return Path(getter())
    base_path = getattr(folder_paths, "base_path", None)
    if base_path:
        return Path(base_path) / "user"
    return Path.cwd() / "user"


def resolve_templates_path(request=None, server_instance=None, *, create_dir: bool = False) -> Path:
    """Resolve the active ComfyUI user's ``moss-layout-ui/templates.json`` path."""
    user_manager = getattr(server_instance, "user_manager", None)
    if user_manager is not None and request is not None:
        get_filepath = getattr(user_manager, "get_request_user_filepath", None)
        if callable(get_filepath):
            try:
                resolved = get_filepath(request, TEMPLATE_SUBPATH, create_dir=create_dir)
                if resolved:
                    return Path(resolved)
            except (TypeError, ValueError):
                pass
            except PermissionError as exc:
                raise TemplateStoreError("无权访问 ComfyUI 用户目录。") from exc

    user_id = DEFAULT_USER_ID
    if user_manager is not None and request is not None:
        get_user_id = getattr(user_manager, "get_request_user_id", None)
        if callable(get_user_id):
            try:
                user_id = _safe_user_id(get_user_id(request))
            except Exception:
                user_id = DEFAULT_USER_ID

    path = _get_user_directory() / user_id / Path(TEMPLATE_SUBPATH)
    if create_dir:
        path.parent.mkdir(parents=True, exist_ok=True)
    return path


def format_display_path(path: Path, user_dir: Path | None = None) -> str:
    """Return a concise POSIX-style display path for UI status messages."""
    try:
        root = user_dir if user_dir is not None else _get_user_directory()
        rel = path.resolve().relative_to(root.resolve().parent)
        return rel.as_posix()
    except Exception:
        return path.as_posix()


def load_templates_file(path: Path) -> tuple[list[dict], bool]:
    """Load and validate templates from ``path``. Returns ``(templates, exists)``."""
    if not path.exists():
        return [], False
    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise TemplateStoreError(f"无法读取模板库文件：{exc}") from exc
    if not raw_text.strip():
        return [], True
    try:
        parsed = json.loads(raw_text)
    except ValueError as exc:
        raise TemplateStoreError("模板库 JSON 格式损坏，原文件已保留，请修复或手动重置。") from exc
    return validate_templates(parsed), True


def save_templates_file(path: Path, templates) -> list[dict]:
    """Validate and atomically write formatted JSON to ``path``."""
    normalized = validate_templates(templates)
    payload = json.dumps(normalized, ensure_ascii=False, indent=2) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=path.parent,
            prefix=".templates.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = handle.name
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
    except OSError as exc:
        raise TemplateStoreError(f"无法写入模板库文件：{exc}") from exc
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
    return normalized


def reset_templates_file(path: Path) -> bool:
    """Delete the template file if present. Returns True if a file was removed."""
    if not path.exists():
        return False
    try:
        path.unlink()
        return True
    except OSError as exc:
        raise TemplateStoreError(f"无法重置模板库文件：{exc}") from exc


def register_routes(server_instance=None) -> bool:
    """Register ComfyUI HTTP routes for template library persistence (idempotent)."""
    if server_instance is None:
        try:
            from server import PromptServer  # type: ignore[import-not-found]
        except ImportError:
            return False
        server_instance = getattr(PromptServer, "instance", None)
    if server_instance is None:
        return False
    if server_instance in _registered_servers:
        return True

    routes = getattr(server_instance, "routes", None)
    if routes is None:
        return False

    from aiohttp import web  # type: ignore[import-not-found]

    @routes.get(ROUTE_PATH)
    async def get_templates(request):
        try:
            path = resolve_templates_path(request, server_instance, create_dir=False)
            display = format_display_path(path)
            templates, exists = load_templates_file(path)
            return web.json_response({"templates": templates, "exists": exists, "path": display})
        except TemplateStoreError as exc:
            display = ""
            try:
                display = format_display_path(resolve_templates_path(request, server_instance, create_dir=False))
            except Exception:
                pass
            return web.json_response({"error": str(exc), "path": display}, status=422)

    @routes.put(ROUTE_PATH)
    async def put_templates(request):
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "请求体必须是有效的 JSON。"}, status=400)
        items = body.get("templates") if isinstance(body, dict) else body
        try:
            path = resolve_templates_path(request, server_instance, create_dir=True)
            saved = save_templates_file(path, items)
            display = format_display_path(path)
            return web.json_response({"templates": saved, "exists": True, "path": display})
        except TemplateStoreError as exc:
            return web.json_response({"error": str(exc)}, status=400)

    @routes.delete(ROUTE_PATH)
    async def delete_templates(request):
        try:
            path = resolve_templates_path(request, server_instance, create_dir=False)
            reset_templates_file(path)
            display = format_display_path(path)
            return web.json_response({"templates": [], "exists": False, "path": display})
        except TemplateStoreError as exc:
            return web.json_response({"error": str(exc)}, status=500)

    _registered_servers.add(server_instance)
    return True
