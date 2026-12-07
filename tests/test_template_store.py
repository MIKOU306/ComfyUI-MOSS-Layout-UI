"""Unit tests for ComfyUI user-directory template library storage."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import types
import unittest


def _run_coro(coro):
    try:
        coro.send(None)
    except StopIteration as stop:
        return stop.value
    raise AssertionError("Coroutine unexpectedly yielded")

ROOT = Path(__file__).resolve().parent.parent


def _load_package_modules():
    pkg_name = "moss_layout_ui_testpkg"
    if pkg_name not in sys.modules:
        pkg = types.ModuleType(pkg_name)
        pkg.__path__ = [str(ROOT)]
        sys.modules[pkg_name] = pkg

    def load_sub(name: str):
        full = f"{pkg_name}.{name}"
        if full in sys.modules:
            return sys.modules[full]
        spec = importlib.util.spec_from_file_location(full, ROOT / f"{name}.py")
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        sys.modules[full] = mod
        spec.loader.exec_module(mod)
        return mod

    schema = load_sub("layout_schema")
    store = load_sub("template_store")
    return schema, store


layout_schema, template_store = _load_package_modules()


def _sample_entry(entry_id="user-demo-1", name="自定义海报"):
    layout = layout_schema.default_layout(1024, 1536)
    layout["global_prompt"] = "复古海报"
    return {"id": entry_id, "name": name, "layout": layout}


class TemplateStoreFileTests(unittest.TestCase):
    def test_save_load_and_reset_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "user" / "default" / "moss-layout-ui" / "templates.json"
            items, exists = template_store.load_templates_file(target)
            self.assertEqual(items, [])
            self.assertFalse(exists)

            saved = template_store.save_templates_file(target, [_sample_entry()])
            self.assertEqual(len(saved), 1)
            self.assertTrue(target.exists())

            # Formatted UTF-8 JSON with trailing newline (Git-friendly) and no leftover .tmp files
            raw = target.read_text(encoding="utf-8")
            self.assertIn("自定义海报", raw)
            self.assertTrue(raw.endswith("\n"))
            self.assertIn("\n  {\n", raw)
            self.assertEqual([p.name for p in target.parent.iterdir()], ["templates.json"])

            loaded, exists = template_store.load_templates_file(target)
            self.assertTrue(exists)
            self.assertEqual(loaded, saved)

            self.assertTrue(template_store.reset_templates_file(target))
            self.assertFalse(target.exists())
            self.assertFalse(template_store.reset_templates_file(target))

    def test_corrupted_file_raises_without_overwriting(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "templates.json"
            target.write_text("{broken json", encoding="utf-8")
            with self.assertRaises(template_store.TemplateStoreError):
                template_store.load_templates_file(target)
            self.assertEqual(target.read_text(encoding="utf-8"), "{broken json")

    def test_validation_rejects_invalid_entries(self):
        valid = _sample_entry()
        with self.assertRaises(template_store.TemplateStoreError):
            template_store.validate_templates({"not": "a list"})
        with self.assertRaises(template_store.TemplateStoreError):
            template_store.validate_templates([{**valid, "id": "builtin-1"}])
        with self.assertRaises(template_store.TemplateStoreError):
            template_store.validate_templates([valid, valid])
        with self.assertRaises(template_store.TemplateStoreError):
            template_store.validate_templates([{**valid, "name": "   "}])
        with self.assertRaises(template_store.TemplateStoreError):
            template_store.validate_templates([{**valid, "layout": {}}])

    def test_resolve_path_uses_user_manager(self):
        with tempfile.TemporaryDirectory() as tmp:
            user_dir = Path(tmp) / "user"
            called = {}

            class FakeUserManager:
                def get_request_user_filepath(self, request, file, create_dir=True):
                    called["file"] = file
                    called["create_dir"] = create_dir
                    p = user_dir / "alice" / file
                    if create_dir:
                        p.parent.mkdir(parents=True, exist_ok=True)
                    return str(p)

            class FakeServer:
                user_manager = FakeUserManager()

            path = template_store.resolve_templates_path(object(), FakeServer(), create_dir=True)
            self.assertEqual(called, {"file": "moss-layout-ui/templates.json", "create_dir": True})
            self.assertEqual(path, user_dir / "alice" / "moss-layout-ui" / "templates.json")
            self.assertEqual(
                template_store.format_display_path(path, user_dir=user_dir),
                "user/alice/moss-layout-ui/templates.json",
            )


class TemplateStoreRouteTests(unittest.TestCase):
    def test_http_routes_get_put_delete_and_corrupted_422(self):
        with tempfile.TemporaryDirectory() as tmp:
            user_dir = Path(tmp) / "user"
            handlers = {}

            class FakeRoutes:
                def get(self, path):
                    def deco(fn):
                        handlers[("GET", path)] = fn
                        return fn
                    return deco

                def put(self, path):
                    def deco(fn):
                        handlers[("PUT", path)] = fn
                        return fn
                    return deco

                def delete(self, path):
                    def deco(fn):
                        handlers[("DELETE", path)] = fn
                        return fn
                    return deco

            class FakeUserManager:
                def get_request_user_filepath(self, request, file, create_dir=True):
                    p = user_dir / "default" / file
                    if create_dir:
                        p.parent.mkdir(parents=True, exist_ok=True)
                    return str(p)

            class FakeServer:
                routes = FakeRoutes()
                user_manager = FakeUserManager()

            class FakeResponse:
                def __init__(self, data, status=200):
                    self.data = data
                    self.status = status

            fake_aiohttp = types.ModuleType("aiohttp")
            fake_web = types.ModuleType("aiohttp.web")
            fake_web.json_response = lambda data, status=200: FakeResponse(data, status=status)
            fake_aiohttp.web = fake_web

            class FakeRequest:
                def __init__(self, payload=None):
                    self._payload = payload

                async def json(self):
                    if isinstance(self._payload, Exception):
                        raise self._payload
                    return self._payload

            prev_aiohttp = sys.modules.get("aiohttp")
            sys.modules["aiohttp"] = fake_aiohttp
            try:
                server = FakeServer()
                self.assertTrue(template_store.register_routes(server))
                # Idempotent second registration
                self.assertTrue(template_store.register_routes(server))

                get_h = handlers[("GET", template_store.ROUTE_PATH)]
                put_h = handlers[("PUT", template_store.ROUTE_PATH)]
                del_h = handlers[("DELETE", template_store.ROUTE_PATH)]

                # Initial GET -> empty
                res = _run_coro(get_h(FakeRequest()))
                self.assertEqual(res.status, 200)
                self.assertEqual(res.data["templates"], [])
                self.assertFalse(res.data["exists"])

                # PUT valid entry
                entry = _sample_entry("user-r1", "接口测试模板")
                res = _run_coro(put_h(FakeRequest({"templates": [entry]})))
                self.assertEqual(res.status, 200)
                self.assertEqual(len(res.data["templates"]), 1)

                # GET populated
                res = _run_coro(get_h(FakeRequest()))
                self.assertEqual(res.status, 200)
                self.assertTrue(res.data["exists"])
                self.assertEqual(res.data["templates"][0]["name"], "接口测试模板")

                # PUT invalid payload -> 400
                res = _run_coro(put_h(FakeRequest({"templates": [{"id": "bad"}]})))
                self.assertEqual(res.status, 400)

                # Corrupt file on disk -> GET returns 422
                disk_file = user_dir / "default" / "moss-layout-ui" / "templates.json"
                disk_file.write_text("not-json", encoding="utf-8")
                res = _run_coro(get_h(FakeRequest()))
                self.assertEqual(res.status, 422)
                self.assertIn("error", res.data)

                # DELETE resets even corrupted file
                res = _run_coro(del_h(FakeRequest()))
                self.assertEqual(res.status, 200)
                self.assertFalse(disk_file.exists())
            finally:
                if prev_aiohttp is None:
                    sys.modules.pop("aiohttp", None)
                else:
                    sys.modules["aiohttp"] = prev_aiohttp


if __name__ == "__main__":
    unittest.main()
