"""升级回归测试：梗库/黑话数据层、面板路由、配置项与页面契约。"""

from __future__ import annotations

import asyncio
import gzip
import json
import re
import sys
import tempfile
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT.parent))

# 无 AstrBot 运行时的便携兜底（有真实 AstrBot 时不走这里）
try:  # pragma: no cover
    import astrbot  # noqa: F401
except Exception:  # pragma: no cover
    import logging

    astrbot = types.ModuleType("astrbot")
    api = types.ModuleType("astrbot.api")
    api.logger = logging.getLogger("meme_test")
    web = types.ModuleType("astrbot.api.web")
    web.json_response = None
    web.request = None
    event = types.ModuleType("astrbot.api.event")
    event.AstrMessageEvent = object

    class _Filter:
        class EventMessageType:
            ALL = 1

        @staticmethod
        def event_message_type(*a, **k):
            return lambda f: f

        @staticmethod
        def command(*a, **k):
            return lambda f: f

        @staticmethod
        def on_llm_request(*a, **k):
            return lambda f: f

    event.filter = _Filter
    star = types.ModuleType("astrbot.api.star")
    star.Context = object

    class _Star:
        def __init__(self, context=None):
            self.context = context

    star.Star = _Star
    star.StarTools = types.SimpleNamespace(get_data_dir=lambda *a, **k: Path(tempfile.gettempdir()))
    sys.modules.update(
        {
            "astrbot": astrbot,
            "astrbot.api": api,
            "astrbot.api.web": web,
            "astrbot.api.event": event,
            "astrbot.api.star": star,
        }
    )

import astrbot_plugin_meme_like_human.meme_kb as meme_kb_mod
import astrbot_plugin_meme_like_human.panel_api as panel_api
import astrbot_plugin_meme_like_human.jargon_store as jargon_store
from astrbot_plugin_meme_like_human.meme_kb import MemeKnowledge
from astrbot_plugin_meme_like_human.jargon_store import JargonStore

PLUGIN = "astrbot_plugin_meme_like_human"


def _make_bundle(dirpath: Path, entries):
    dirpath.mkdir(parents=True, exist_ok=True)
    payload = {"attribution": {"required_notice": "test-source"}, "entries": entries}
    with gzip.open(dirpath / "memes.json.gz", "wt", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False)


async def _new_kb(tmp: Path, entries):
    data_dir = tmp / "data"
    bundle = tmp / "bundle"
    _make_bundle(bundle, entries)
    kb = MemeKnowledge(data_dir, bundle, {"deepseek_api_key": ""})
    await kb.initialize()
    return kb, data_dir, bundle


ENTRIES = [
    {"t": "蚌埠住了", "m": "绷不住了，忍不住笑或崩溃", "o": "贴吧", "d": "2021", "tag": ["谐音"]},
    {"t": "典", "m": "经典，多含讽刺", "o": "", "d": ""},
    {"t": "新梗测试", "m": "默认释义", "o": "网络", "d": "2025"},
]


class MemeKbTest(unittest.TestCase):
    def test_crud_hidden_restore_and_protection(self):
        async def run():
            with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
                tmp = Path(td)
                kb, data_dir, bundle = await _new_kb(tmp, ENTRIES)
                self.assertEqual(kb.total, 3)
                self.assertTrue(kb.match("蚌埠住了"))
                # 新增手动词条即时生效
                rec = kb.panel_save(
                    term="手动词条", meaning="手动释义", origin="测试", year="2026", tags="a,b"
                )
                self.assertEqual(rec["source"], "manual")
                self.assertEqual(rec["tags"], ["a", "b"])
                self.assertTrue(kb.match("手动词条"))
                with self.assertRaises(ValueError):
                    kb.panel_save(term="手动词条", meaning="重复")
                # 改内置词条 -> manual 覆盖；重新初始化不被内置同步冲掉
                builtin = kb.lookup_row_for_test if hasattr(kb, "lookup_row_for_test") else None
                row = kb._conn.execute(
                    "SELECT id FROM memes WHERE term_key=?", ("蚌埠住了",)
                ).fetchone()
                self.assertIsNotNone(row)
                edited = kb.panel_save(
                    id=row["id"], term="蚌埠住了", meaning="改过的释义", origin="贴吧", year="2021"
                )
                self.assertEqual(edited["source"], "manual")
                self.assertEqual(edited["meaning"], "改过的释义")
                kb2 = MemeKnowledge(data_dir, bundle, {})
                await kb2.initialize()
                again = kb2._conn.execute(
                    "SELECT meaning, source FROM memes WHERE term_key=?", ("蚌埠住了",)
                ).fetchone()
                self.assertEqual(again["meaning"], "改过的释义")
                self.assertEqual(again["source"], "manual")
                # 删除内置 -> 隐藏，重新初始化不复活；可 restore
                row2 = kb2._conn.execute(
                    "SELECT id FROM memes WHERE term_key=?", ("典",)
                ).fetchone()
                res = kb2.panel_delete(row2["id"])
                self.assertTrue(res["hidden"])
                self.assertIsNone(kb2.panel_get(row2["id"]))
                kb3 = MemeKnowledge(data_dir, bundle, {})
                await kb3.initialize()
                self.assertFalse(kb3.match("典"))
                self.assertEqual(kb3.panel_stats()["hidden"], 1)
                hidden_list = kb3.panel_list(source="hidden")
                self.assertEqual(hidden_list["total"], 1)
                restored = kb3.panel_restore(term="典")
                self.assertEqual(restored["source"], "builtin")
                self.assertTrue(kb3.match("典"))
                # 搜索 Key 状态
                self.assertEqual(kb3.key_status()["source"], "none")
                kb3.fallback_key_getter = lambda: "sk-deepseek-test-key"
                status = kb3.key_status()
                self.assertTrue(status["configured"])
                self.assertEqual(status["source"], "provider")
                self.assertNotIn("sk-deepseek", json.dumps(status))
                # 恢复全部内置
                allres = kb3.panel_restore_all_builtin()
                self.assertGreaterEqual(allres["updated"], 2)
                for inst in (kb, kb2, kb3):
                    await inst.terminate()

        asyncio.run(run())

    def test_jargon_store_edit_scope_and_manual_protect(self):
        with tempfile.TemporaryDirectory() as td:
            store = JargonStore(Path(td) / "jargon.db")
            umo = "aiocqhttp:GroupMessage:123"
            rec = store.add_manual("测试黑话", "原始含义", is_global=False, scopes=[umo])
            self.assertIsNotNone(rec)
            self.assertIn(umo, rec["chat_scopes"])
            self.assertTrue(any(r["content"] == "测试黑话" for r in store.all_for_match(umo)))
            self.assertFalse(any(r["content"] == "测试黑话" for r in store.all_for_match("other")))
            edited = store.update_entry(rec["id"], meaning="新含义", is_global=False, scopes=[umo])
            self.assertEqual(edited["meaning"], "新含义")
            self.assertEqual(edited["created_by"], "manual")
            self.assertFalse(JargonStore.should_infer(edited))
            store.save_inference("测试黑话", "AI覆盖", True, 100, 100)
            self.assertEqual(store.get(rec["id"])["meaning"], "新含义")
            listed = store.list_entries(q="测试", status="learned")
            self.assertEqual(listed["total"], 1)
            self.assertTrue(store.list_scopes())
            self.assertTrue(store.delete_by_id(rec["id"]))
            store.close()


class PanelApiTest(unittest.TestCase):
    def _setup(self, tmp: Path):
        async def make_kb():
            return await _new_kb(tmp, ENTRIES)

        kb, data_dir, bundle = asyncio.run(make_kb())
        store = JargonStore(data_dir / "jargon.db")
        store.add_manual("群内测试", "群里的意思", is_global=True)
        schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
        config = dict(schema_defaults(schema))

        class Config(dict):
            saved = 0
            fail_save = False

            def save_config(self):
                if Config.fail_save:
                    raise RuntimeError("disk full")
                Config.saved += 1
                return None

        cfg = Config(config)

        class Ctx:
            def get_all_providers(self):
                return [
                    types.SimpleNamespace(provider_config={"id": "provider-a", "type": "openai"}),
                    types.SimpleNamespace(provider_config={"id": "provider-b", "type": "deepseek"}),
                    types.SimpleNamespace(provider_config={"id": "前缀/agnes-3.0-flash", "type": "openai"}),
                ]

            def get_provider_by_id(self, pid):
                if pid in ("provider-a", "前缀/agnes-3.0-flash"):
                    return object()
                return None

        import astrbot_plugin_meme_like_human.main as main_mod

        plugin = object.__new__(main_mod.MemeLikeHumanPlugin)
        plugin.context = Ctx()
        plugin.config = cfg
        plugin.schema = schema
        plugin.data_dir = data_dir
        plugin.kb = kb
        plugin.store = store
        plugin.miner = None
        plugin.meme_enabled = True
        plugin.inject_enabled = True
        plugin.inject_max_memes = 2
        plugin.inject_max_chars = 120
        plugin.jargon_enabled = True
        plugin.learn_frequency = 40
        plugin.extract_max = 10
        plugin.learn_daily_max = 30
        plugin.infer_daily_max = 20
        plugin.jargon_inject_max = 5
        plugin.jargon_inject_chars = 150
        plugin.listen_private = False
        plugin.blacklist = set()
        plugin._panel_api = None
        plugin._limiter = main_mod.RateLimiter()
        plugin.get_schema = lambda: schema
        return plugin, kb, store, cfg

    def test_routes_and_host_match(self):
        import re

        class Ctx:
            def __init__(self):
                self.registered_web_apis = []

            def register_web_api(self, route, handler, methods, desc):
                self.registered_web_apis.append((route, handler, list(methods), desc))

        api = panel_api.PanelApi(object())
        ctx = Ctx()
        done = api.register(ctx)
        self.assertEqual(len(done), len(api.routes()))
        self.assertGreaterEqual(len(done), 14)
        for route, handler, methods, _desc in ctx.registered_web_apis:
            self.assertTrue(route.startswith(PLUGIN + "/panel/"))
            tail = route.split("/panel/", 1)[1]
            subpath = "/" + PLUGIN + "/panel/" + tail
            pattern = "/" + re.escape(route.strip("/")).replace("/", "/")
            self.assertTrue(re.fullmatch(re.escape(route), route))
            self.assertTrue(subpath.endswith(tail))
            self.assertIn(methods[0], ("GET", "POST"))
            self.assertTrue(callable(handler))
        removed = api.unregister(ctx)
        self.assertEqual(removed, len(done))
        self.assertEqual(ctx.registered_web_apis, [])

    def test_handlers_end_to_end(self):
        class FakeReq:
            def __init__(self):
                self.query = {}
                self._json = {}
                self.username = "tester"

            async def json(self, default=None):
                return self._json

        old_req = panel_api._web_request
        old_resp = panel_api._json_response
        panel_api._web_request = FakeReq()
        panel_api._json_response = None
        try:
            with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
                plugin, kb, store, cfg = self._setup(Path(td))
                api = panel_api.PanelApi(plugin)
                # memes list
                panel_api._web_request.query = {"q": "蚌埠", "page": "1", "page_size": "10"}
                resp = asyncio.run(api.h_memes())
                self.assertEqual(resp["status"], "ok")
                self.assertEqual(resp["data"]["total"], 1)
                # meme save
                panel_api._web_request._json = {
                    "term": "面板新词", "meaning": "面板加的", "origin": "测试", "year": "2026", "tags": "面板"
                }
                resp = asyncio.run(api.h_meme_save())
                self.assertEqual(resp["status"], "ok")
                self.assertEqual(resp["data"]["item"]["source"], "manual")
                self.assertTrue(kb.match("面板新词"))
                # jargon save scoped
                panel_api._web_request._json = {
                    "content": "群内新词", "meaning": "新含义", "is_global": False,
                    "scopes": ["aiocqhttp:GroupMessage:1"],
                }
                resp = asyncio.run(api.h_jargon_save())
                self.assertEqual(resp["status"], "ok")
                # 非全局无作用域拒绝
                panel_api._web_request._json = {
                    "content": "无作用域", "meaning": "x", "is_global": False, "scopes": []
                }
                resp = asyncio.run(api.h_jargon_save())
                self.assertEqual(resp["status"], "error")
                # 设置读取：19 项全覆盖，密钥脱敏
                panel_api._web_request.query = {}
                resp = asyncio.run(api.h_settings())
                self.assertEqual(resp["status"], "ok")
                keys = [it["key"] for g in resp["data"]["groups"] for it in g["items"]]
                self.assertEqual(len(keys), 19)
                all_schema_keys = {k for k, v in plugin.schema.items() if v.get("type") != "object"}
                self.assertEqual(set(keys), all_schema_keys)
                secret = [it for g in resp["data"]["groups"] for it in g["items"] if it["key"] == "deepseek_api_key"][0]
                self.assertTrue(secret["secret"])
                self.assertNotIn("current", secret)
                # 保存设置：合法/非法/写盘失败
                cfg["deepseek_api_key"] = "sk-secret-123456"
                panel_api._web_request._json = {"values": {"inject_max_memes": 3, "learn_frequency": 9999}}
                resp = asyncio.run(api.h_settings_save())
                results = {r["key"]: r for r in resp["data"]["results"]}
                self.assertTrue(results["inject_max_memes"]["ok"])
                self.assertFalse(results["learn_frequency"]["ok"])
                self.assertEqual(plugin.inject_max_memes, 3)
                # 密钥留空跳过
                panel_api._web_request._json = {"key": "deepseek_api_key", "value": ""}
                resp = asyncio.run(api.h_settings_save())
                self.assertTrue(resp["data"]["results"][0].get("skipped"))
                # 预览
                panel_api._web_request._json = {"text": "蚌埠住了 群内测试", "umo": ""}
                resp = asyncio.run(api.h_preview())
                self.assertEqual(resp["status"], "ok")
                self.assertTrue(resp["data"]["meme"]["hits"])
                # 写盘失败如实回执
                cfg_cls = type(cfg)
                cfg_cls.fail_save = True
                res = plugin.apply_setting("inject_max_chars", 150)
                self.assertTrue(res["ok"])
                self.assertFalse(res["saved"])
                self.assertIn("重启后会回到旧值", res["message"])
                cfg_cls.fail_save = False
                # 保存配置键：合法 provider 通过，不存在的被拒绝
                res = plugin.apply_setting("provider_id", "provider-a")
                self.assertTrue(res["ok"])
                self.assertEqual(plugin.config["provider_id"], "provider-a")
                bad = plugin.apply_setting("provider_id", "no-such-provider")
                self.assertFalse(bad["ok"])
                self.assertIn("不存在", bad["message"])
                # bootstrap 对失效 provider_id 给出同模型建议
                cfg["provider_id"] = "agnes-3.0-flash"
                res = asyncio.run(api.h_bootstrap())
                self.assertEqual(res["status"], "ok")
                self.assertTrue(res["data"]["provider_id_invalid"])
                self.assertEqual(res["data"]["provider_id_suggestion"], "前缀/agnes-3.0-flash")
                # 不含密钥
                self.assertNotIn("sk-secret", json.dumps(resp, ensure_ascii=False))
                store.close()
        finally:
            panel_api._web_request = old_req
            panel_api._json_response = old_resp

    def test_deepseek_key_resolver_list_keys(self):
        import astrbot_plugin_meme_like_human.main as main_mod

        plugin = object.__new__(main_mod.MemeLikeHumanPlugin)
        plugin.context = types.SimpleNamespace(
            get_config=lambda: {
                "provider_sources": [
                    {
                        "id": "disabled", "enable": False,
                        "api_base": "https://api.deepseek.com/v1", "key": ["sk-disabled"],
                    },
                    {
                        "id": "real", "enable": True, "provider_type": "chat_completion",
                        "type": "openai_chat_completion",
                        "api_base": "https://api.deepseek.com/v1",
                        "key": ["sk-test-key-123456"],
                    },
                ]
            }
        )
        self.assertEqual(plugin._resolve_deepseek_key(), "sk-test-key-123456")

    def test_schema_and_page_contract(self):
        schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
        self.assertEqual(len(schema), 19)
        self.assertEqual(schema["provider_id"].get("_special"), "select_provider")
        self.assertEqual(schema["blacklist_groups"]["type"], "text")
        grouped = set()
        for _gid, _title, _note, keys in panel_api.SETTING_GROUPS:
            grouped.update(keys)
        self.assertEqual(grouped, set(schema.keys()))
        html = (ROOT / "views" / "panel" / "index.html").read_text(encoding="utf-8")
        self.assertIn("bridge-sdk.js", html)
        self.assertNotIn("https://", html)
        self.assertNotIn("http://", html)
        used = set()
        for _h, sub, _m in panel_api.PanelApi(object()).routes():
            if sub == "meme":
                continue
            used.add(sub)
        for sub in used:
            token = "call('" + sub + "'"
            self.assertIn(token, html, f"前端缺少接口调用: {sub}")
        meta = (ROOT / "metadata.yaml").read_text(encoding="utf-8")
        self.assertIn("version: 1.2.1", meta)
        self.assertIn("views:", meta)
        self.assertIn("name: panel", meta)
        self.assertIn("target: plugin_page", meta)


def schema_defaults(schema):
    out = {}
    for k, v in schema.items():
        if isinstance(v, dict) and v.get("type") != "object":
            out[k] = v.get("default")
    return out


class MemeV2Test(unittest.TestCase):
    def test_sections_alias_enable_and_old_cleanup(self):
        async def run():
            entries = [
                {
                    "t": "原神启动", "m": "开始玩原神", "category": "游戏",
                    "work": "原神", "aliases": ["原神，启动"], "usage": "喊出来",
                    "evidence": ["https://example.com/a"],
                },
                {
                    "t": "灭建国", "m": "灭霸父亲", "category": "影视",
                    "work": "复仇者联盟", "aliases": [], "usage": "",
                    "evidence": [],
                },
                {"t": "老词条", "m": "旧库", "category": "日常"},
            ]
            with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
                tmp = Path(td)
                kb, data_dir, bundle = await _new_kb(tmp, entries)
                self.assertEqual(kb.total, 3)
                self.assertEqual(kb.match("原神启动")[0]["category"], "游戏")
                # 别名匹配：带标点的别名也能命中主词条
                hits = kb.match("原神，启动")
                self.assertTrue(hits)
                self.assertEqual(hits[0]["term"], "原神启动")
                # 分区停用后不再匹配，重新启用后恢复
                kb.set_section_enabled("游戏", False)
                self.assertEqual(kb.match("原神启动"), [])
                self.assertTrue(kb.match("灭建国"))
                kb.set_section_enabled("游戏", True)
                self.assertTrue(kb.match("原神启动"))
                # 单条停用/启用
                rec = [x for x in kb.panel_list(q="原神启动")["items"] if x["term"] == "原神启动"][0]
                kb.set_enabled(rec["id"], False)
                self.assertEqual(kb.match("原神启动"), [])
                kb.set_enabled(rec["id"], True)
                self.assertTrue(kb.match("原神启动"))
                # 面板统计按分区
                stats = kb.panel_stats()
                self.assertEqual(stats["by_section"].get("游戏"), 1)
                self.assertEqual(stats["enabled"], 3)
                await kb.terminate()
                # 旧 builtin 清理：换新快照后旧内置词条被删除
                _make_bundle(bundle, [{"t": "新库梗", "m": "新", "category": "游戏"}])
                kb2 = MemeKnowledge(data_dir, bundle, {"deepseek_api_key": ""})
                await kb2.initialize()
                self.assertEqual(kb2.total, 1)
                self.assertEqual(kb2.match("原神启动"), [])
                self.assertTrue(kb2.match("新库梗"))
                await kb2.terminate()

        asyncio.run(run())


class MemeDataTest(unittest.TestCase):
    def test_bundled_data_has_10k_and_examples(self):
        path = ROOT / "data" / "memes.json.gz"
        with gzip.open(path, "rt", encoding="utf-8") as f:
            data = json.load(f)
        entries = data["entries"]
        self.assertGreaterEqual(len(entries), 10000)
        self.assertEqual(data["count"], len(entries))
        terms = {e["t"] for e in entries}
        for t in ("进攻D点", "某建国/某桂芬", "神经病", "安东星"):
            self.assertIn(t, terms)
        keys = [re.sub(r"[\s\W_]+", "", e["t"]).lower() for e in entries]
        self.assertEqual(len(keys), len(set(keys)))
        self.assertTrue(all((e.get("m") or "").strip() for e in entries))


if __name__ == "__main__":
    unittest.main(verbosity=2)
