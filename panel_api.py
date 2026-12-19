"""网页面板后端。

路由通过 context.register_web_api 注册，路径必须带插件名前缀：
    <plugin_name>/panel/<sub>
宿主 dashboard/api/plugins.py 的 _match_registered_web_api 会用 "/" + subpath
做 re.fullmatch，前缀少了就整排“未找到该路由”。
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from astrbot.api import logger

try:  # 4.27.5+；老宿主没有这一层，整块面板降级为不注册
    from astrbot.api.web import json_response as _json_response
    from astrbot.api.web import request as _web_request
except Exception:  # pragma: no cover
    _json_response = None
    _web_request = None

PLUGIN_NAME = "astrbot_plugin_meme_like_human"
PLUGIN_VERSION = "1.2.1"
AUDIT_MAX_BYTES = 2 * 1024 * 1024
AUDIT_KEEP = 3

#: 设置页分组：顺序即展示顺序；所有 _conf_schema.json 的键都必须落在这两组里
SETTING_GROUPS = (
    (
        "meme",
        "全网梗",
        "梗库查询、聊天注入、兜底搜索与词库更新",
        (
            "meme_enabled",
            "inject_enabled",
            "inject_max_memes",
            "inject_max_chars",
            "search_enabled",
            "deepseek_api_key",
            "search_per_min",
            "search_daily_max",
            "auto_update_dict",
        ),
    ),
    (
        "jargon",
        "群内黑话",
        "黑话收集、提取、推断与注入，以及黑话分析专用模型",
        (
            "jargon_enabled",
            "learn_frequency",
            "extract_max",
            "learn_daily_max",
            "infer_daily_max",
            "inject_max",
            "jargon_inject_max_chars",
            "provider_id",
            "listen_private",
            "blacklist_groups",
        ),
    ),
)

SECRET_KEYS = ("deepseek_api_key",)


def _respond(payload: dict):
    if _json_response is None:  # pragma: no cover
        return payload
    return _json_response(payload)


def ok(data: Any = None, **extra: Any):
    body: dict = {"status": "ok", "data": data}
    body.update(extra)
    return _respond(body)


def fail(message: str, code: str = "error", **extra: Any):
    body: dict = {"status": "error", "code": code, "message": str(message)}
    body.update(extra)
    return _respond(body)


class PanelApi:
    plugin_name = PLUGIN_NAME

    def __init__(self, plugin: Any):
        self._plugin = plugin
        self._log = logger

    # ------------------------------------------------------------ 路由注册

    def routes(self):
        return [
            ("h_bootstrap", "bootstrap", ["GET"]),
            ("h_memes", "memes", ["GET"]),
            ("h_meme", "meme", ["GET"]),
            ("h_meme_save", "meme/save", ["POST"]),
            ("h_meme_delete", "meme/delete", ["POST"]),
            ("h_meme_restore", "meme/restore", ["POST"]),
            ("h_meme_restore_all", "meme/restore_all", ["POST"]),
            ("h_meme_toggle", "meme/toggle", ["POST"]),
            ("h_section_save", "section/save", ["POST"]),
            ("h_jargon", "jargon", ["GET"]),
            ("h_jargon_save", "jargon/save", ["POST"]),
            ("h_jargon_delete", "jargon/delete", ["POST"]),
            ("h_preview", "preview", ["POST"]),
            ("h_settings", "settings", ["GET"]),
            ("h_settings_save", "settings/save", ["POST"]),
            ("h_settings_reset", "settings/reset", ["POST"]),
        ]

    def register(self, context: Any) -> list[str]:
        done: list[str] = []
        register = getattr(context, "register_web_api", None)
        if not callable(register):
            logger.info("[玩梗] 宿主没有 register_web_api，面板接口未注册")
            return done
        for handler_name, sub, methods in self.routes():
            handler = getattr(self, handler_name, None)
            if handler is None:
                continue
            route = f"{self.plugin_name}/panel/{sub}"
            try:
                register(route, handler, methods, f"玩梗面板: {sub}")
                done.append(sub)
            except Exception as exc:  # 单条失败不影响其余
                logger.warning(f"[玩梗] 注册面板接口 {sub} 失败: {exc}")
        return done

    def unregister(self, context: Any) -> int:
        """停用插件时摘掉本实例注册的路由（宿主停用不会自动清）。"""
        apis = getattr(context, "registered_web_apis", None)
        if not isinstance(apis, list):
            return 0
        prefix = f"{self.plugin_name}/panel/"
        removed = 0
        keep = []
        for item in apis:
            route = item[0] if isinstance(item, (tuple, list)) and len(item) >= 2 else None
            handler = item[1] if isinstance(item, (tuple, list)) and len(item) >= 2 else None
            owner = getattr(handler, "__self__", None)
            if isinstance(route, str) and route.startswith(prefix) and owner is self:
                removed += 1
                continue
            keep.append(item)
        if removed:
            apis[:] = keep
        return removed

    # ------------------------------------------------------------ 请求辅助

    @property
    def _plugin_ref(self):
        return self._plugin

    def _query(self, key: str, default: str = "") -> str:
        req = _web_request
        if req is None:
            return default
        query = getattr(req, "query", None)
        if query is None:
            return default
        try:
            value = query.get(key, default)
        except Exception:
            return default
        return default if value is None else str(value)

    async def _body(self) -> dict:
        req = _web_request
        if req is None:
            return {}
        try:
            data = await req.json(default={})
        except Exception:
            return {}
        return data if isinstance(data, dict) else {}

    def _who(self) -> str:
        req = _web_request
        return str(getattr(req, "username", "") or "") if req is not None else ""

    def _audit(self, action: str, target: str, success: bool, detail: str = "") -> None:
        try:
            data_dir = getattr(self._plugin, "data_dir", None)
            if data_dir is None:
                return
            path = Path(data_dir) / "panel_audit.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.exists() and path.stat().st_size > AUDIT_MAX_BYTES:
                for idx in range(AUDIT_KEEP - 1, 0, -1):
                    src = path.with_name(f"panel_audit.{idx}.jsonl")
                    dst = path.with_name(f"panel_audit.{idx + 1}.jsonl")
                    if src.exists():
                        src.replace(dst)
                path.replace(path.with_name("panel_audit.1.jsonl"))
            line = json.dumps(
                {
                    "at": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "who": self._who()[:64],
                    "action": action,
                    "target": str(target)[:120],
                    "success": bool(success),
                    "detail": str(detail)[:300],
                },
                ensure_ascii=False,
            )
            with path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except Exception:
            pass

    # ------------------------------------------------------------ 只读接口

    async def h_bootstrap(self, **_kw: Any):
        p = self._plugin
        stats: dict = {"memes": {}, "jargon": {}}
        try:
            stats["memes"] = p.kb.panel_stats()
        except Exception as exc:
            stats["memes"] = {"error": f"{type(exc).__name__}: {exc}"}
        try:
            stats["jargon"] = p.store.stats() if p.store is not None else {"total": 0}
        except Exception as exc:
            stats["jargon"] = {"error": f"{type(exc).__name__}: {exc}"}
        providers: list[dict] = []
        try:
            lister = getattr(getattr(p, "context", None), "get_all_providers", None)
            seen = set()
            for prov in (lister() if callable(lister) else []) or []:
                cfg = getattr(prov, "provider_config", None)
                if not isinstance(cfg, dict):
                    continue
                pid = str(cfg.get("id") or "").strip()
                if not pid or pid in seen:
                    continue
                seen.add(pid)
                providers.append(
                    {
                        "id": pid,
                        "label": f"{pid}（{cfg.get('type') or cfg.get('model') or 'provider'}）",
                    }
                )
        except Exception:
            providers = []
        scopes: list[dict] = []
        try:
            if p.store is not None:
                scopes = p.store.list_scopes()
        except Exception:
            scopes = []
        key_status = {}
        try:
            key_status = p.kb.key_status()
        except Exception:
            key_status = {"configured": False, "source": "none", "masked": ""}
        host_version = ""
        try:
            import astrbot  # noqa: PLC0415

            host_version = str(getattr(astrbot, "__version__", "") or "")
        except Exception:
            host_version = ""
        sections: list[dict] = []
        try:
            sections = p.kb.get_sections()
        except Exception:
            sections = []
        current_provider = str((p.config or {}).get("provider_id") or "")
        provider_ids = {x["id"] for x in providers}
        provider_suggestion = ""
        if current_provider and current_provider not in provider_ids:
            for item in providers:
                pid = item["id"]
                if pid.endswith("/" + current_provider) or pid.split("/")[-1] == current_provider:
                    provider_suggestion = pid
                    break
        cfg = getattr(p, "config", None) or {}
        search_enabled = bool(cfg.get("search_enabled", True))
        return ok(
            {
                "plugin": self.plugin_name,
                "version": PLUGIN_VERSION,
                "host_version": host_version,
                "data_dir": str(getattr(p, "data_dir", "") or ""),
                "stats": stats,
                "providers": providers,
                "sections": sections,
                "scopes": scopes,
                "key_status": key_status,
                "search_enabled": search_enabled,
                "search_ready": bool(search_enabled and key_status.get("configured")),
                "provider_id": current_provider,
                "provider_id_suggestion": provider_suggestion,
                "provider_id_invalid": bool(current_provider and current_provider not in provider_ids),
                "flags": {
                    "meme_enabled": bool(getattr(p, "meme_enabled", True)),
                    "jargon_enabled": bool(getattr(p, "jargon_enabled", True)),
                },
            }
        )

    async def h_memes(self, **_kw: Any):
        p = self._plugin
        try:
            data = p.kb.panel_list(
                q=self._query("q", ""),
                source=self._query("source", ""),
                section=self._query("section", ""),
                enabled=self._query("enabled", ""),
                page=int(self._query("page", "1") or 1),
                page_size=int(self._query("page_size", "50") or 50),
                sort=self._query("sort", "term"),
            )
            return ok(data)
        except Exception as exc:
            return fail(f"读取词库失败：{exc}")

    async def h_meme(self, **_kw: Any):
        p = self._plugin
        raw = self._query("id", "")
        try:
            rid = int(raw)
        except Exception:
            return fail("缺少有效的词条 id")
        try:
            item = p.kb.panel_get(rid)
        except Exception as exc:
            return fail(f"读取词条失败：{exc}")
        if item is None:
            return fail("词条不存在")
        return ok({"item": item})

    async def h_jargon(self, **_kw: Any):
        p = self._plugin
        if p.store is None:
            return fail("黑话库未初始化")
        try:
            data = p.store.list_entries(
                q=self._query("q", ""),
                scope=self._query("scope", ""),
                status=self._query("status", ""),
                page=int(self._query("page", "1") or 1),
                page_size=int(self._query("page_size", "50") or 50),
            )
            return ok(data)
        except Exception as exc:
            return fail(f"读取黑话库失败：{exc}")

    async def h_settings(self, **_kw: Any):
        p = self._plugin
        schema = getattr(p, "schema", None) or {}
        config = getattr(p, "config", None) or {}
        items: dict[str, dict] = {}
        for key, spec in schema.items():
            if not isinstance(spec, dict) or spec.get("type") == "object":
                continue
            item = {
                "key": key,
                "description": spec.get("description") or key,
                "hint": spec.get("hint") or "",
                "type": spec.get("type") or "string",
                "default": spec.get("default"),
                "minimum": spec.get("minimum", spec.get("min")),
                "maximum": spec.get("maximum", spec.get("max")),
                "options": spec.get("options"),
                "labels": spec.get("labels"),
                "special": spec.get("_special"),
                "condition": spec.get("condition"),
                "collapsed": bool(spec.get("collapsed")),
                "secret": key in SECRET_KEYS,
            }
            if key in SECRET_KEYS:
                status = {}
                try:
                    status = p.kb.key_status() if key == "deepseek_api_key" else {}
                except Exception:
                    status = {"configured": bool(config.get(key))}
                item.pop("current", None)
                item["has_value"] = bool(status.get("configured"))
                item["masked"] = status.get("masked") or ""
                item["source"] = status.get("source") or ("config" if config.get(key) else "none")
                item["skip_blank"] = True
            else:
                item["current"] = config.get(key, spec.get("default"))
            items[key] = item
        groups = []
        grouped = set()
        for gid, title, note, keys in SETTING_GROUPS:
            g_items = [items[k] for k in keys if k in items]
            grouped.update(k for k in keys if k in items)
            groups.append({"id": gid, "title": title, "note": note, "items": g_items})
        leftovers = [items[k] for k in items if k not in grouped]
        if leftovers:
            groups.append({"id": "other", "title": "其他", "note": "", "items": leftovers})
        providers = []
        try:
            lister = getattr(getattr(p, "context", None), "get_all_providers", None)
            seen = set()
            for prov in (lister() if callable(lister) else []) or []:
                cfg = getattr(prov, "provider_config", None)
                if not isinstance(cfg, dict):
                    continue
                pid = str(cfg.get("id") or "").strip()
                if pid and pid not in seen:
                    seen.add(pid)
                    providers.append({"id": pid, "label": str(cfg.get("model") or cfg.get("type") or pid)})
        except Exception:
            providers = []
        return ok({"groups": groups, "providers": providers})

    # ------------------------------------------------------------ 写接口

    async def h_meme_save(self, **_kw: Any):
        p = self._plugin
        body = await self._body()
        try:
            rid = body.get("id")
            rid = int(rid) if rid not in (None, "") else None
            item = p.kb.panel_save(
                id=rid,
                term=str(body.get("term") or ""),
                meaning=str(body.get("meaning") or ""),
                origin=str(body.get("origin") or ""),
                year=str(body.get("year") or ""),
                tags=body.get("tags") or "",
                usage=str(body.get("usage") or ""),
                other=str(body.get("other") or ""),
                aliases=body.get("aliases") or "",
                keywords=body.get("keywords") or "",
                category=str(body.get("category") or "日常"),
                work=str(body.get("work") or ""),
                evidence=body.get("evidence") or [],
                safety=str(body.get("safety") or "safe"),
                enabled=bool(body.get("enabled", True)),
            )
            self._audit("meme_save", item.get("term", ""), True)
            return ok({"item": item, "stats": p.kb.panel_stats()})
        except ValueError as exc:
            self._audit("meme_save", str(body.get("term") or ""), False, str(exc))
            return fail(str(exc))
        except Exception as exc:
            self._audit("meme_save", str(body.get("term") or ""), False, str(exc))
            return fail(f"保存词条失败：{exc}")

    async def h_meme_toggle(self, **_kw: Any):
        p = self._plugin
        body = await self._body()
        try:
            rid = int(body.get("id"))
            enabled = bool(body.get("enabled"))
            res = p.kb.set_enabled(rid, enabled)
            self._audit("meme_toggle", str(rid), True, str(enabled))
            return ok({"item": res, "stats": p.kb.panel_stats()})
        except Exception as exc:
            self._audit("meme_toggle", str(body.get("id") or ""), False, str(exc))
            return fail(str(exc))

    async def h_section_save(self, **_kw: Any):
        p = self._plugin
        body = await self._body()
        try:
            section = str(body.get("section") or "").strip()
            enabled = bool(body.get("enabled"))
            res = p.kb.set_section_enabled(section, enabled)
            self._audit("section_save", section, True, str(enabled))
            return ok({"section": res, "stats": p.kb.panel_stats()})
        except Exception as exc:
            self._audit("section_save", str(body.get("section") or ""), False, str(exc))
            return fail(str(exc))

    async def h_meme_delete(self, **_kw: Any):
        p = self._plugin
        body = await self._body()
        try:
            rid = int(body.get("id"))
            res = p.kb.panel_delete(rid)
            self._audit("meme_delete", res.get("term", ""), True)
            return ok({"deleted": res, "stats": p.kb.panel_stats()})
        except Exception as exc:
            self._audit("meme_delete", str(body.get("id") or ""), False, str(exc))
            return fail(str(exc))

    async def h_meme_restore(self, **_kw: Any):
        p = self._plugin
        body = await self._body()
        try:
            rid = body.get("id")
            rid = int(rid) if rid not in (None, "") else None
            item = p.kb.panel_restore(id=rid, term=str(body.get("term") or ""))
            self._audit("meme_restore", item.get("term", ""), True)
            return ok({"item": item, "stats": p.kb.panel_stats()})
        except Exception as exc:
            self._audit("meme_restore", str(body.get("term") or body.get("id") or ""), False, str(exc))
            return fail(str(exc))

    async def h_meme_restore_all(self, **_kw: Any):
        p = self._plugin
        body = await self._body()
        if not body.get("confirm"):
            return fail("恢复全部内置词库需要确认（confirm=true）")
        try:
            res = p.kb.panel_restore_all_builtin()
            self._audit("meme_restore_all", "all", True, json.dumps(res, ensure_ascii=False))
            return ok({"result": res, "stats": p.kb.panel_stats()})
        except Exception as exc:
            self._audit("meme_restore_all", "all", False, str(exc))
            return fail(f"恢复失败：{exc}")

    async def h_jargon_save(self, **_kw: Any):
        p = self._plugin
        if p.store is None:
            return fail("黑话库未初始化")
        body = await self._body()
        try:
            rid = body.get("id")
            rid = int(rid) if rid not in (None, "") else None
            content = str(body.get("content") or "").strip()
            meaning = str(body.get("meaning") or "").strip()
            is_global = bool(body.get("is_global"))
            scopes = body.get("scopes")
            if isinstance(scopes, str):
                scopes = [x.strip() for x in scopes.replace("，", ",").split(",") if x.strip()]
            if scopes is None:
                scopes = []
            if not content:
                return fail("黑话词条不能为空")
            if not is_global and not scopes:
                return fail("请至少选择一个群作用域，或勾选“全局”")
            if rid is None:
                rec = p.store.add_manual(content, meaning, is_global=is_global, scopes=scopes)
                if rec is None:
                    return fail("录入失败（词条长度需 2-12 个字符）")
            else:
                rec = p.store.update_entry(
                    rid,
                    content=content,
                    meaning=meaning,
                    scopes=scopes,
                    is_global=is_global,
                )
                if rec is None:
                    return fail("黑话词条不存在")
            self._audit("jargon_save", content, True)
            return ok({"item": rec, "stats": p.store.stats()})
        except ValueError as exc:
            self._audit("jargon_save", str(body.get("content") or ""), False, str(exc))
            return fail(str(exc))
        except Exception as exc:
            self._audit("jargon_save", str(body.get("content") or ""), False, str(exc))
            return fail(f"保存黑话失败：{exc}")

    async def h_jargon_delete(self, **_kw: Any):
        p = self._plugin
        if p.store is None:
            return fail("黑话库未初始化")
        body = await self._body()
        try:
            rid = int(body.get("id"))
            ok_deleted = p.store.delete_by_id(rid)
            self._audit("jargon_delete", str(rid), ok_deleted)
            if not ok_deleted:
                return fail("黑话词条不存在")
            return ok({"deleted": True, "stats": p.store.stats()})
        except Exception as exc:
            self._audit("jargon_delete", str(body.get("id") or ""), False, str(exc))
            return fail(f"删除黑话失败：{exc}")

    async def h_preview(self, **_kw: Any):
        p = self._plugin
        body = await self._body()
        text = str(body.get("text") or "").strip()
        umo = str(body.get("umo") or "").strip()
        if not text:
            return fail("请输入要预览的聊天内容")
        try:
            return ok(p.preview_injection(text, umo))
        except Exception as exc:
            return fail(f"预览失败：{exc}")

    async def h_settings_save(self, **_kw: Any):
        p = self._plugin
        body = await self._body()
        force_clear = bool(body.get("force_clear"))
        if isinstance(body.get("values"), dict):
            values = dict(body.get("values"))
        elif "key" in body:
            values = {str(body.get("key")): body.get("value")}
        else:
            values = {k: v for k, v in body.items() if k not in ("force_clear",)}
        results = []
        for key, value in values.items():
            if key in SECRET_KEYS and (value is None or str(value).strip() == "") and not force_clear:
                results.append(
                    {"ok": True, "key": key, "skipped": True, "message": "留空不修改密钥"}
                )
                continue
            try:
                res = p.apply_setting(key, value)
            except Exception as exc:
                res = {
                    "ok": False, "key": key, "effective": None, "saved": False,
                    "message": f"保存失败：{exc}",
                }
            results.append(res)
            self._audit("setting_save", key, bool(res.get("ok")), str(res.get("message") or ""))
        return ok(
            {
                "results": results,
                "ok": all(r.get("ok") for r in results),
                "saved": all(r.get("saved", True) for r in results if r.get("ok")),
            }
        )

    async def h_settings_reset(self, **_kw: Any):
        p = self._plugin
        body = await self._body()
        schema = getattr(p, "schema", None) or {}
        if isinstance(body.get("keys"), list):
            keys = [str(k) for k in body["keys"]]
        elif body.get("key"):
            keys = [str(body["key"])]
        else:
            keys = list(body.keys()) if body else []
        results = []
        for key in keys:
            spec = schema.get(key)
            if not isinstance(spec, dict):
                results.append({"ok": False, "key": key, "message": f"不认识配置项：{key}", "saved": False})
                continue
            default = spec.get("default")
            try:
                res = p.apply_setting(key, default)
            except Exception as exc:
                res = {"ok": False, "key": key, "message": f"重置失败：{exc}", "saved": False}
            results.append(res)
            self._audit("setting_reset", key, bool(res.get("ok")), str(res.get("message") or ""))
        return ok(
            {
                "results": results,
                "ok": all(r.get("ok") for r in results),
                "saved": all(r.get("saved", True) for r in results if r.get("ok")),
            }
        )
