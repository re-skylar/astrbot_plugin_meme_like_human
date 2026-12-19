"""全网梗知识库：加载词库、建索引、匹配、查询、兜底搜索。

设计要点：
- 词库打包在 data/memes.json.gz（约 0.9MB），首次加载时建成 SQLite 索引
- 匹配用首字索引（first char -> 词条列表），10k 词库下 <1ms
- 兜底搜索只在「问梗句式」且本地未命中时触发，避免乱花钱
- source 字段区分 builtin / search / manual，词库更新时不会冲掉自学习数据
"""

from __future__ import annotations

import asyncio
import gzip
import json
import re
import threading
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

import aiohttp

from astrbot.api import logger

# ---------------------------------------------------------------- 常量

#: 词库更新源。旧版 AI 泛词库已停用；现在词库来自 cnmeme.wiki 快照，
#: 随插件版本发布，不再从旧源覆盖。
DICT_SOURCES: tuple[str, ...] = ()

DEEPSEEK_SEARCH_URL = "https://api.deepseek.com/v1/tools/search"

#: 判定「用户在问这个梗是什么意思」的句式
ASK_PATTERN = re.compile(
    r"(?:是|这)?(?:什么|啥|啥子)(?:梗|意思|来头|来历|出处|玩法|玩意儿)"
    r"|(?:怎么|如何)(?:用|接|玩)"
    r"|什么梗|啥梗|什么意思|啥意思"
)

#: 匹配时忽略的字符（保留字母数字汉字）
_IGNORE_RE = re.compile(r"[\s\u3000,，.。!！?？;；:：'\"“”‘’()（）\[\]【】<>《》~～`@#$%^&*+=|/\\-]+")

MIN_TERM_LEN = 1
"""最短词条长度。

允许单字（草、淦、典、蚌 都是真梗），但单字误报率高，
所以单字只在「独立成词」时才算命中 —— 见 _is_standalone。
"""

#: 单字命中时，若紧邻这些常用字则视为普通用字，不算梗
#: 说明：这张表越大越保守（少误报），越小越激进（多命中）。取平衡。
_COMMON_NEIGHBORS = set(
    # 高频虚词与代词
    "的了在是有和人这那中大为上个国我以要他时来用们生到作地于出就分对成会"
    "可主发年动同工也能下过子说产种面而方后多定行学法所民得经十三之进着等部"
    "度家电力里如水化高自二理起小物现实加量都两体制机当使点从业本去把性好应"
    "开它合还因由其些然前外天政四日社义事平形相全表间样与关各重新线内数正心"
    "反你明看原又么利比或但质气第向道命此变条只没结解问意建月公无系军很情者"
    "最立代想已通并提直题党程展五果料象员革位入常文总次品式活设及管特件长求"
    "老头基资边流路级少图山统接知较将组见计别她手角期根论运农指几九区强放决"
    "西被干做必战先回则任取据处队南给色光门即保治北造百规热领七海口东导器压"
    "志世金增争济阶油思术极交受联什认六共权收证改清己美再采转更单风切打白教"
    "速花带安场身车例真务具万每目至达走积示议声报斗完类八离华名确才科张信马"
    "节话米整空元况今集温传土许步群广石记需段研界拉林律叫且究观越织装影算低"
    "持音众书布复容儿须际商非验连断深难近矿千周委素技备半办青省列习响约支般"
    "史感劳便团往酸历市克何除消构府称太准精值号率族维划选标写存候毛亲快效斯"
    "院查江型眼王按格养易置派层片始却专状育厂京识适属圆包住调满县局照参红细"
    "引听铁严龙飞"
    # 高频副词与连接词
    "很挺真太最更还也比较稍微几乎将近大约的确确实简直实在本来原本居然竟然"
    "当然果然显然必然自然突然忽然立刻马上顿时随即接着然后于是因此所以但是"
    "不过可是然而而且并且况且何况甚至乃至至于关于对于由于为了按照根据依据"
    # 常见动词与形容词
    "说讲道问答想觉得认为希望打算准备开始结束继续停止变化成为叫做算是"
    "好坏多少大小长短高低快慢新旧美丑强弱难易真假对错行不行可以能够"
    # 网络高频字
    "咋啥啥啥嘛嘞呐捏噢嗷嗯哦呵嘿哈嘻唉哎诶额咦咩咯啦喔哟"
)

MAX_MATCH_PER_MSG = 5

#: 单条消息最多计入几个单字梗（单字噪声大，限流保精度）
MAX_SINGLE_MATCH = 1


class MemeKnowledge:
    """梗知识库。一个实例对应一个插件实例。"""

    def __init__(self, data_dir: Path, bundled_dir: Path, config: dict[str, Any]):
        self.data_dir = data_dir
        self.bundled_dir = bundled_dir
        self.config = config

        self._db_path = data_dir / "memes.db"
        self._conn = None
        self._lock = asyncio.Lock()

        # 内存索引：首字 -> [(term, term_id, meaning, origin, year), ...]
        self._index: dict[str, list[tuple[str, int, str, str, str]]] = defaultdict(list)
        # term_id -> 完整记录
        self._records: dict[int, dict] = {}
        self._total = 0
        self._license_info: dict[str, Any] = {}

        # 限流状态
        self._session_hits: dict[str, list[float]] = defaultdict(list)
        self._daily_count = 0
        self._daily_date = ""

        # 后台任务
        self._tasks: set[asyncio.Task] = set()
        # 面板写库与索引刷新互斥（sqlite 连接跨线程复用）
        self._db_lock = threading.RLock()
        # 打包词库默认值：term_key -> {term, meaning, origin, year, tags}
        self._bundled_index: dict[str, dict] = {}
        self._key_to_id: dict[str, int] = {}
        self._id_to_key: dict[int, str] = {}
        # 外部提供 DeepSeek Key 的兜底（例如从 AstrBot provider 配置探测）
        self.fallback_key_getter = None

    # ------------------------------------------------------------ 生命周期

    async def initialize(self) -> None:
        """读取打包词库 -> 建 SQLite -> 建内存索引。"""
        t0 = time.time()
        payload = self._read_bundled()

        if payload is None:
            logger.error("[玩梗] 找不到内置词库，功能A将不可用")
            return

        self._license_info = payload.get("attribution") or {}
        entries = payload.get("entries") or []
        if not entries:
            logger.error("[玩梗] 内置词库为空")
            return

        self._bundled_index = {}
        for e in entries:
            t = (e.get("t") or "").strip()
            k = _normalize(t)
            if k and k not in self._bundled_index:
                self._bundled_index[k] = {
                    "term": t,
                    "meaning": (e.get("m") or "").strip(),
                    "origin": (e.get("o") or "").strip(),
                    "year": (e.get("d") or "").strip(),
                    "tags": ",".join(e.get("tag") or []),
                    "usage": (e.get("usage") or "").strip(),
                    "other": (e.get("other") or "").strip(),
                    "aliases": ",".join(e.get("aliases") or []),
                    "keywords": ",".join(e.get("keywords") or []),
                    "category": (e.get("category") or "日常").strip(),
                    "work": (e.get("work") or "").strip(),
                    "evidence": json.dumps(e.get("evidence") or [], ensure_ascii=False),
                    "safety": (e.get("safety") or "safe").strip(),
                }

        self._conn = await asyncio.to_thread(self._open_db)
        await asyncio.to_thread(self._sync_builtin, entries)
        await asyncio.to_thread(self._load_index)

        cost = (time.time() - t0) * 1000
        logger.info(
            f"[玩梗] 词库就绪：{self._total} 条，索引构建耗时 {cost:.0f}ms"
        )
        notice = self._license_info.get("required_notice")
        if notice:
            logger.info(f"[玩梗] 词库署名：{notice}")

    async def terminate(self) -> None:
        for t in list(self._tasks):
            t.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        if self._conn is not None:
            def _close_db() -> None:
                with self._db_lock:
                    try:
                        self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                    except Exception:
                        pass
                    try:
                        self._conn.close()
                    except Exception:
                        pass

            try:
                await asyncio.to_thread(_close_db)
            except Exception:
                pass
            self._conn = None

    # ------------------------------------------------------------ 读取内置词库

    def _read_bundled(self) -> dict | None:
        gz = self.bundled_dir / "memes.json.gz"
        raw = self.bundled_dir / "memes.json"

        if gz.exists():
            try:
                with gzip.open(gz, "rt", encoding="utf-8") as f:
                    return json.load(f)
            except Exception as e:
                logger.warning(f"[玩梗] 读取 gz 词库失败，尝试未压缩版：{e}")

        if raw.exists():
            try:
                with open(raw, encoding="utf-8") as f:
                    return json.load(f)
            except Exception as e:
                logger.error(f"[玩梗] 读取词库失败：{e}")
        return None

    # ------------------------------------------------------------ SQLite

    def _open_db(self):
        import sqlite3

        self.data_dir.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(
            str(self._db_path), check_same_thread=False, timeout=15
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=8000")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS memes(
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                term        TEXT NOT NULL,
                term_key    TEXT NOT NULL UNIQUE,
                meaning     TEXT NOT NULL DEFAULT '',
                origin      TEXT NOT NULL DEFAULT '',
                year        TEXT NOT NULL DEFAULT '',
                tags        TEXT NOT NULL DEFAULT '',
                source      TEXT NOT NULL DEFAULT 'builtin',
                hit_count   INTEGER NOT NULL DEFAULT 0,
                last_hit_at REAL NOT NULL DEFAULT 0,
                updated_at  REAL NOT NULL DEFAULT 0,
                usage       TEXT NOT NULL DEFAULT '',
                other       TEXT NOT NULL DEFAULT '',
                aliases     TEXT NOT NULL DEFAULT '',
                keywords    TEXT NOT NULL DEFAULT '',
                category    TEXT NOT NULL DEFAULT '日常',
                work        TEXT NOT NULL DEFAULT '',
                evidence    TEXT NOT NULL DEFAULT '',
                safety      TEXT NOT NULL DEFAULT 'safe',
                enabled     INTEGER NOT NULL DEFAULT 1
            )
            """
        )
        existing_cols = {r[1] for r in conn.execute("PRAGMA table_info(memes)")}
        for col, ddl in (
            ("usage", "TEXT NOT NULL DEFAULT ''"),
            ("other", "TEXT NOT NULL DEFAULT ''"),
            ("aliases", "TEXT NOT NULL DEFAULT ''"),
            ("keywords", "TEXT NOT NULL DEFAULT ''"),
            ("category", "TEXT NOT NULL DEFAULT '日常'"),
            ("work", "TEXT NOT NULL DEFAULT ''"),
            ("evidence", "TEXT NOT NULL DEFAULT ''"),
            ("safety", "TEXT NOT NULL DEFAULT 'safe'"),
            ("enabled", "INTEGER NOT NULL DEFAULT 1"),
        ):
            if col not in existing_cols:
                conn.execute(f"ALTER TABLE memes ADD COLUMN {col} {ddl}")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS meme_sections(
                section     TEXT PRIMARY KEY,
                enabled     INTEGER NOT NULL DEFAULT 1
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_term_key ON memes(term_key)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_source ON memes(source)")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS meme_hidden(
                term_key    TEXT PRIMARY KEY,
                hidden_at   REAL NOT NULL
            )
            """
        )
        conn.commit()
        return conn

    @staticmethod
    def _builtin_fields(e: dict) -> tuple:
        """把一条内置词库记录整理成 memes 表的字段元组。"""
        return (
            (e.get("m") or "").strip(),
            (e.get("o") or "").strip(),
            (e.get("d") or "").strip(),
            ",".join(e.get("tag") or []),
            (e.get("usage") or "").strip(),
            (e.get("other") or "").strip(),
            ",".join(e.get("aliases") or []),
            ",".join(e.get("keywords") or []),
            (e.get("category") or "日常").strip() or "日常",
            (e.get("work") or "").strip(),
            json.dumps(e.get("evidence") or [], ensure_ascii=False),
            (e.get("safety") or "safe").strip() or "safe",
        )

    def _sync_builtin(self, entries: list[dict]) -> None:
        """把内置词库同步进 SQLite。

        规则：
        - 旧词库（不在当前内置快照里的 builtin 行）直接删除，不再保留；
        - 当前内置快照里的 builtin 行同步最新字段，保留命中统计和启用状态；
        - source='manual'/'search' 的行是用户数据，一律不覆盖；
        - meme_hidden 里的 term_key 尊重用户隐藏，不再插回；
        - 不再属于当前快照的隐藏记录一并清理。
        """
        now = time.time()
        new_keys: set[str] = set()
        for e in entries:
            term = (e.get("t") or "").strip()
            if term:
                key = _normalize(term)
                if key:
                    new_keys.add(key)
        with self._db_lock:
            cur = self._conn.cursor()
            hidden = {row[0] for row in cur.execute("SELECT term_key FROM meme_hidden")}
            existing = {
                row[0]: row[1]
                for row in cur.execute("SELECT term_key, source FROM memes")
            }
            # 1) 旧词库直接删除（用户明确要求：旧的不要）
            stale = [
                k for k, s in existing.items() if s == "builtin" and k not in new_keys
            ]
            if stale:
                cur.executemany(
                    "DELETE FROM memes WHERE term_key=? AND source='builtin'",
                    [(k,) for k in stale],
                )
                for k in stale:
                    existing.pop(k, None)
            stale_hidden = [k for k in hidden if k not in new_keys]
            if stale_hidden:
                cur.executemany(
                    "DELETE FROM meme_hidden WHERE term_key=?",
                    [(k,) for k in stale_hidden],
                )
                hidden -= set(stale_hidden)

            inserted: list[tuple] = []
            updated = 0
            for e in entries:
                term = (e.get("t") or "").strip()
                if not term:
                    continue
                key = _normalize(term)
                if not key or key in hidden:
                    continue
                fields = self._builtin_fields(e)
                src = existing.get(key)
                if src is None:
                    inserted.append(
                        (term, key, *fields, "builtin", now)
                    )
                    existing[key] = "builtin"
                elif src == "builtin":
                    cur.execute(
                        """
                        UPDATE memes
                           SET term=?, meaning=?, origin=?, year=?, tags=?,
                               usage=?, other=?, aliases=?, keywords=?, category=?,
                               work=?, evidence=?, safety=?, updated_at=?
                         WHERE term_key=? AND source='builtin'
                        """,
                        (term, *fields, now, key),
                    )
                    updated += 1
            if inserted:
                cur.executemany(
                    """
                    INSERT OR IGNORE INTO memes
                        (term, term_key, meaning, origin, year, tags,
                         usage, other, aliases, keywords, category,
                         work, evidence, safety, source, updated_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    inserted,
                )
            self._conn.commit()
        if inserted:
            logger.info(f"[玩梗] 词库新增 {len(inserted)} 条内置记录")
        if updated:
            logger.debug(f"[玩梗] 词库同步刷新 {updated} 条内置记录")
        if stale:
            logger.info(f"[玩梗] 已清理旧词库 {len(stale)} 条")

    def _load_index(self) -> None:
        """把全部可见词条读进内存，建首字索引（隐藏/禁用词条不参与匹配）。"""
        with self._db_lock:
            disabled_sections = {
                r[0]
                for r in self._conn.execute(
                    "SELECT section FROM meme_sections WHERE enabled=0"
                )
            }
            rows = self._conn.execute(
                """
                SELECT m.id, m.term, m.meaning, m.origin, m.year, m.tags,
                       m.source, m.term_key, m.usage, m.other, m.aliases,
                       m.keywords, m.category, m.work, m.evidence, m.safety
                  FROM memes m
                  LEFT JOIN meme_hidden h ON m.term_key = h.term_key
                 WHERE h.term_key IS NULL AND m.enabled = 1
                """
            ).fetchall()
        index: dict[str, list[tuple[str, int]]] = defaultdict(list)
        records: dict[int, dict] = {}
        key_to_id: dict[str, int] = {}
        id_to_key: dict[int, str] = {}
        for row in rows:
            (
                rid, term, meaning, origin, year, tags, source, term_key,
                usage, other, aliases, keywords, category, work, evidence, safety,
            ) = row
            if len(term) < MIN_TERM_LEN:
                continue
            if category and category in disabled_sections:
                continue
            records[rid] = {
                "id": rid,
                "term": term,
                "meaning": meaning,
                "origin": origin,
                "year": year,
                "tags": tags,
                "source": source,
                "term_key": term_key,
                "usage": usage or "",
                "other": other or "",
                "aliases": aliases or "",
                "keywords": keywords or "",
                "category": category or "日常",
                "work": work or "",
                "evidence": evidence or "",
                "safety": safety or "safe",
            }
            seen_terms = {term}
            index[term[0]].append((term, rid))
            for alias in re.split(r"[,，、]+", str(aliases or "")):
                alias = alias.strip()
                if not alias or alias in seen_terms or len(alias) < MIN_TERM_LEN:
                    continue
                seen_terms.add(alias)
                index[alias[0]].append((alias, rid))
            key_to_id[term_key] = rid
            id_to_key[rid] = term_key
        # 长词优先，避免短词抢匹配
        for lst in index.values():
            lst.sort(key=lambda x: len(x[0]), reverse=True)
        self._index = index
        self._records = records
        self._key_to_id = key_to_id
        self._id_to_key = id_to_key
        self._total = len(records)

    # ------------------------------------------------------------ 匹配

    def match(self, text: str, limit: int = MAX_MATCH_PER_MSG) -> list[dict]:
        """从文本中找出命中的梗（含别名）。

        策略：最长匹配优先。先用索引收集所有「可能命中」的候选，再按
        匹配长度降序逐个确认，已占用的字符区间不再参与后续匹配。
        """
        if not text or not self._records:
            return []

        clean, orig_pos = _clean_with_pos(text)
        if not clean:
            return []

        boundary: set[int] = set()
        for k in range(len(orig_pos) - 1):
            if orig_pos[k + 1] - orig_pos[k] > 1:
                boundary.add(k)
                boundary.add(k + 1)

        candidates: list[tuple[int, int, str, int]] = []
        n = len(clean)
        for i in range(n):
            for match_text, rid in self._index.get(clean[i], ()):
                if clean.startswith(match_text, i):
                    candidates.append((i, len(match_text), match_text, rid))

        if not candidates:
            return []

        candidates.sort(key=lambda x: (-x[1], x[0]))

        used = [False] * n
        found: list[dict] = []
        seen_ids: set[int] = set()
        single_count = 0

        for start, length, match_text, rid in candidates:
            if len(found) >= limit:
                break
            if rid in seen_ids:
                continue
            end = start + length
            if any(used[start:end]):
                continue
            if length == 1:
                if single_count >= MAX_SINGLE_MATCH:
                    continue
                if not _is_standalone(clean, start, boundary):
                    continue
                single_count += 1
            rec = self._records.get(rid)
            if rec is None:
                continue
            used[start:end] = [True] * length
            seen_ids.add(rid)
            found.append(
                {
                    "id": rid,
                    "term": rec["term"],
                    "matched": match_text,
                    "meaning": rec["meaning"],
                    "origin": rec["origin"],
                    "year": rec["year"],
                    "usage": rec["usage"],
                    "aliases": rec["aliases"],
                    "category": rec["category"],
                    "work": rec["work"],
                    "evidence": rec["evidence"],
                    "safety": rec["safety"],
                    "tags": rec["tags"],
                    "pos": start,
                }
            )

        found.sort(key=lambda h: clean.find(h["matched"]))
        return found

    # ------------------------------------------------------------ 查询

    async def lookup(self, term: str) -> dict | None:
        """精确查询一个词条。"""
        key = _normalize(term)
        if not key:
            return None

        row = await asyncio.to_thread(self._lookup_sync, key)
        if row:
            await self._touch(row["id"])
            return dict(row)
        return None

    def _lookup_sync(self, key: str):
        with self._db_lock:
            return self._conn.execute(
                "SELECT id, term, meaning, origin, year, tags, source, hit_count, "
                "usage, other, aliases, keywords, category, work, evidence, safety, enabled "
                "FROM memes WHERE term_key=?",
                (key,),
            ).fetchone()

    async def _touch(self, rid: int) -> None:
        def _do():
            with self._db_lock:
                self._conn.execute(
                    "UPDATE memes SET hit_count=hit_count+1, last_hit_at=? WHERE id=?",
                    (time.time(), rid),
                )
                self._conn.commit()

        try:
            await asyncio.to_thread(_do)
        except Exception:
            pass

    # ------------------------------------------------------------ 兜底搜索

    def _resolve_key(self) -> tuple[str, str]:
        """返回 (key, source)。source: config / provider / none。"""
        key = (self.config.get("deepseek_api_key") or "").strip()
        if key:
            return key, "config"
        getter = getattr(self, "fallback_key_getter", None)
        if callable(getter):
            try:
                k = str(getter() or "").strip()
                if k:
                    return k, "provider"
            except Exception:
                pass
        return "", "none"

    def _get_api_key(self) -> str:
        return self._resolve_key()[0]

    def key_status(self) -> dict:
        """面板展示用：不回传明文 Key。"""
        key, source = self._resolve_key()
        masked = ""
        if key:
            masked = ("…" + key[-4:]) if len(key) >= 8 else "••••"
        return {"configured": bool(key), "source": source, "masked": masked}

    async def search_online(self, term: str, umo: str = "") -> dict | None:
        """调 DeepSeek 搜索兜底。成功则写回本地库。"""
        if not self.config.get("search_enabled", True):
            return None
        if not self._allow_search(umo):
            return None

        key = self._get_api_key()
        if not key:
            return None

        query = f"{term} 梗 什么意思 出处"
        body = {"query": query[:128], "count": 2}

        try:
            timeout = aiohttp.ClientTimeout(total=12)
            async with aiohttp.ClientSession(timeout=timeout) as sess:
                async with sess.post(
                    DEEPSEEK_SEARCH_URL,
                    headers={
                        "Authorization": f"Bearer {key}",
                        "Content-Type": "application/json",
                    },
                    json=body,
                ) as resp:
                    if resp.status != 200:
                        logger.warning(f"[玩梗] 搜索返回 {resp.status}")
                        return None
                    data = await resp.json()
        except Exception as e:
            logger.warning(f"[玩梗] 搜索失败：{e}")
            return None

        results = data.get("results") or []
        if not results:
            return None

        summary = (results[0].get("summary") or "").strip()
        if not summary:
            summary = (results[0].get("snippet") or "").strip()
        if not summary:
            return None

        meaning = _condense(summary, 60)
        origin = (results[0].get("site_name") or "").strip()[:20] or "不详"

        rec = await self._save_search_result(term, meaning, origin)
        self._bump_search_count()
        return rec

    async def _save_search_result(
        self, term: str, meaning: str, origin: str
    ) -> dict | None:
        key = _normalize(term)
        if not key:
            return None

        def _do():
            now = time.time()
            with self._db_lock:
                if self._conn.execute(
                    "SELECT 1 FROM meme_hidden WHERE term_key=?", (key,)
                ).fetchone():
                    return None
                row = self._conn.execute(
                    "SELECT id, source FROM memes WHERE term_key=?", (key,)
                ).fetchone()
                if row:
                    if row["source"] == "manual":
                        return None
                    self._conn.execute(
                        "UPDATE memes SET meaning=?, origin=?, updated_at=?"
                        " WHERE id=? AND source='search'",
                        (meaning, origin, now, row["id"]),
                    )
                    self._conn.commit()
                    return row["id"]
                cur = self._conn.execute(
                    """
                    INSERT INTO memes(term, term_key, meaning, origin, year, tags, source, updated_at)
                    VALUES (?,?,?,?,'','','search',?)
                    """,
                    (term, key, meaning, origin, now),
                )
                self._conn.commit()
                return cur.lastrowid

        try:
            rid = await asyncio.to_thread(_do)
        except Exception as e:
            logger.debug(f"[玩梗] 写回搜索结果失败：{e}")
            return None

        if rid is None:
            return None

        rec = {"id": rid, "term": term, "meaning": meaning, "origin": origin, "year": ""}
        self._load_index()
        return rec

    # ------------------------------------------------------------ 限流

    def _allow_search(self, umo: str) -> bool:
        now = time.time()
        today = time.strftime("%Y-%m-%d")

        if self._daily_date != today:
            self._daily_date = today
            self._daily_count = 0

        daily_max = int(self.config.get("search_daily_max", 200) or 0)
        if daily_max > 0 and self._daily_count >= daily_max:
            return False

        per_min = int(self.config.get("search_per_min", 3) or 0)
        if per_min > 0 and umo:
            hits = self._session_hits[umo]
            hits = [t for t in hits if now - t < 60]
            if len(hits) >= per_min:
                self._session_hits[umo] = hits
                return False
            hits.append(now)
            self._session_hits[umo] = hits
        return True

    def _bump_search_count(self) -> None:
        self._daily_count += 1

    # ------------------------------------------------------------ 词库更新

    def start_update_task(self) -> None:
        if not self.config.get("auto_update_dict", True):
            return
        if self._tasks or self._conn is None:
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        task = asyncio.create_task(self._update_dict())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def stop_update_task(self) -> None:
        """取消正在跑的词库更新任务（面板关闭自动更新时调用）。"""
        for task in list(self._tasks):
            task.cancel()
        self._tasks.clear()

    async def _update_dict(self) -> None:
        """后台拉取最新词库。失败静默。"""
        for url in DICT_SOURCES:
            try:
                timeout = aiohttp.ClientTimeout(total=30)
                async with aiohttp.ClientSession(timeout=timeout) as sess:
                    async with sess.get(url) as resp:
                        if resp.status != 200:
                            continue
                        raw = await resp.read()
                payload = json.loads(raw.decode("utf-8"))
                entries = payload.get("entries") or []
                if len(entries) <= self._total:
                    return
                await asyncio.to_thread(self._sync_builtin, entries)
                await asyncio.to_thread(self._load_index)
                logger.info(f"[玩梗] 词库更新完成，现有 {self._total} 条")
                return
            except Exception as e:
                logger.debug(f"[玩梗] 词库更新失败({url[:40]})：{e}")
                continue

    # ------------------------------------------------------------ 面板管理

    @staticmethod
    def _like_pattern(q: str) -> str:
        q = str(q or "").strip()
        q = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        return f"%{q}%"

    @staticmethod
    def _split_tags(raw) -> list[str]:
        if isinstance(raw, (list, tuple, set)):
            return [str(x).strip() for x in raw if str(x).strip()]
        return [x.strip() for x in re.split(r"[,，、\s]+", str(raw or "")) if x.strip()]

    @staticmethod
    def _split_evidence(raw) -> list[str]:
        if isinstance(raw, (list, tuple, set)):
            return [str(x).strip() for x in raw if str(x).strip()]
        text = str(raw or "").strip()
        if not text:
            return []
        try:
            val = json.loads(text)
            if isinstance(val, list):
                return [str(x).strip() for x in val if str(x).strip()]
        except Exception:
            pass
        return [x.strip() for x in re.split(r"[,\s]+", text) if x.strip()]

    def _panel_row(self, row) -> dict:
        d = dict(row)
        d["tags"] = self._split_tags(d.get("tags"))
        d["aliases"] = self._split_tags(d.get("aliases"))
        d["keywords"] = self._split_tags(d.get("keywords"))
        d["evidence"] = self._split_evidence(d.get("evidence"))
        d["hidden"] = bool(d.pop("hidden", 0))
        d["enabled"] = bool(d.get("enabled", 1))
        key = d.get("term_key") or _normalize(d.get("term") or "")
        d["has_builtin"] = key in self._bundled_index
        return d

    def panel_stats(self) -> dict:
        with self._db_lock:
            rows = self._conn.execute(
                """
                SELECT m.source, COUNT(*) AS c
                  FROM memes m
                  LEFT JOIN meme_hidden h ON m.term_key = h.term_key
                 WHERE h.term_key IS NULL
                 GROUP BY m.source
                """
            ).fetchall()
            sec_rows = self._conn.execute(
                """
                SELECT m.category, COUNT(*) AS c
                  FROM memes m
                  LEFT JOIN meme_hidden h ON m.term_key = h.term_key
                 WHERE h.term_key IS NULL
                 GROUP BY m.category
                """
            ).fetchall()
            hidden = self._conn.execute(
                "SELECT COUNT(*) AS c FROM meme_hidden"
            ).fetchone()["c"]
            total_rows = self._conn.execute(
                "SELECT COUNT(*) AS c FROM memes"
            ).fetchone()["c"]
            enabled = self._conn.execute(
                "SELECT COUNT(*) AS c FROM memes WHERE enabled=1"
            ).fetchone()["c"]
            disabled = self._conn.execute(
                "SELECT COUNT(*) AS c FROM memes WHERE enabled=0"
            ).fetchone()["c"]
        by_source = {str(r["source"]): int(r["c"]) for r in rows}
        by_section = {str(r["category"] or "日常"): int(r["c"]) for r in sec_rows}
        return {
            "total": sum(by_source.values()),
            "by_source": by_source,
            "by_section": by_section,
            "hidden": int(hidden),
            "rows": int(total_rows),
            "bundled": len(self._bundled_index),
            "visible_index": self._total,
            "enabled": int(enabled),
            "disabled": int(disabled),
        }

    def _hidden_entries(self) -> list[dict]:
        with self._db_lock:
            keys = [
                r[0]
                for r in self._conn.execute(
                    "SELECT term_key FROM meme_hidden ORDER BY hidden_at DESC"
                )
            ]
        items: list[dict] = []
        for key in keys:
            b = self._bundled_index.get(key)
            if not b:
                continue
            items.append(
                {
                    "id": None,
                    "term": b["term"],
                    "term_key": key,
                    "meaning": b["meaning"],
                    "origin": b["origin"],
                    "year": b["year"],
                    "tags": self._split_tags(b.get("tags")),
                    "aliases": self._split_tags(b.get("aliases")),
                    "keywords": self._split_tags(b.get("keywords")),
                    "usage": b.get("usage") or "",
                    "other": b.get("other") or "",
                    "category": b.get("category") or "日常",
                    "work": b.get("work") or "",
                    "evidence": self._split_evidence(b.get("evidence")),
                    "safety": b.get("safety") or "safe",
                    "source": "builtin",
                    "hit_count": 0,
                    "hidden": True,
                    "enabled": False,
                    "has_builtin": True,
                }
            )
        return items

    def panel_list(
        self,
        q: str = "",
        source: str = "",
        section: str = "",
        enabled: str = "",
        page: int = 1,
        page_size: int = 50,
        sort: str = "term",
    ) -> dict:
        page = max(1, int(page or 1))
        page_size = max(1, min(int(page_size or 50), 200))
        source = str(source or "").strip().lower()
        section = str(section or "").strip()
        if source == "hidden":
            items = self._hidden_entries()
            needle = str(q or "").strip().lower()
            if needle:
                items = [
                    it
                    for it in items
                    if needle in it["term"].lower() or needle in it["meaning"].lower()
                ]
            if section:
                items = [it for it in items if it.get("category") == section]
            total = len(items)
            start = (page - 1) * page_size
            return {
                "items": items[start : start + page_size],
                "total": total,
                "page": page,
                "page_size": page_size,
                "pages": max(1, (total + page_size - 1) // page_size),
            }

        where = ["h.term_key IS NULL"]
        params: list = []
        needle = str(q or "").strip()
        if needle:
            like = self._like_pattern(needle)
            where.append(
                "(m.term LIKE ? ESCAPE '\\' OR m.meaning LIKE ? ESCAPE '\\'"
                " OR m.aliases LIKE ? ESCAPE '\\')"
            )
            params.extend([like, like, like])
        if source in ("builtin", "manual", "search"):
            where.append("m.source = ?")
            params.append(source)
        if section:
            where.append("m.category = ?")
            params.append(section)
        en = str(enabled).strip().lower()
        if en in ("0", "1", "true", "false"):
            where.append("m.enabled = ?")
            params.append(1 if en in ("1", "true") else 0)
        order = {
            "term": "m.term ASC",
            "hits": "m.hit_count DESC, m.term ASC",
            "updated": "m.updated_at DESC, m.term ASC",
            "section": "m.category ASC, m.term ASC",
        }.get(str(sort or "term"), "m.term ASC")
        where_sql = " WHERE " + " AND ".join(where)
        with self._db_lock:
            total = int(
                self._conn.execute(
                    "SELECT COUNT(*) AS c FROM memes m"
                    " LEFT JOIN meme_hidden h ON m.term_key = h.term_key"
                    + where_sql,
                    params,
                ).fetchone()["c"]
            )
            rows = self._conn.execute(
                "SELECT m.* FROM memes m"
                " LEFT JOIN meme_hidden h ON m.term_key = h.term_key"
                + where_sql
                + f" ORDER BY {order} LIMIT ? OFFSET ?",
                params + [page_size, (page - 1) * page_size],
            ).fetchall()
        return {
            "items": [self._panel_row(r) for r in rows],
            "total": total,
            "page": page,
            "page_size": page_size,
            "pages": max(1, (total + page_size - 1) // page_size),
        }

    def panel_get(self, rid: int) -> dict | None:
        with self._db_lock:
            row = self._conn.execute(
                """
                SELECT m.*, CASE WHEN h.term_key IS NULL THEN 0 ELSE 1 END AS hidden
                  FROM memes m
                  LEFT JOIN meme_hidden h ON m.term_key = h.term_key
                 WHERE m.id = ?
                """,
                (int(rid),),
            ).fetchone()
        return self._panel_row(row) if row else None

    def _assert_free_key(self, key: str, exclude_id: int | None) -> None:
        row = self._conn.execute(
            "SELECT id FROM memes WHERE term_key = ?", (key,)
        ).fetchone()
        if row and (exclude_id is None or int(row["id"]) != int(exclude_id)):
            raise ValueError("已存在同名词条")

    def panel_save(
        self,
        id: int | None = None,
        term: str = "",
        meaning: str = "",
        origin: str = "",
        year: str = "",
        tags=None,
        usage: str = "",
        other: str = "",
        aliases=None,
        keywords=None,
        category: str = "",
        work: str = "",
        evidence=None,
        safety: str = "",
        enabled: bool = True,
    ) -> dict:
        term = str(term or "").strip()
        meaning = str(meaning or "").strip()
        origin = str(origin or "").strip()
        year = str(year or "").strip()
        usage = str(usage or "").strip()
        other = str(other or "").strip()
        category = str(category or "日常").strip() or "日常"
        work = str(work or "").strip()
        safety = str(safety or "safe").strip() or "safe"
        tag_list = self._split_tags(tags)
        alias_list = self._split_tags(aliases)
        keyword_list = self._split_tags(keywords)
        evidence_list = self._split_evidence(evidence)
        if not term:
            raise ValueError("词条名不能为空")
        if len(term) > 64:
            raise ValueError("词条名不能超过 64 个字符")
        key = _normalize(term)
        if not key:
            raise ValueError("词条名去掉标点后为空，换一个写法")
        if not meaning:
            raise ValueError("释义不能为空")
        if len(meaning) > 2000:
            raise ValueError("释义不能超过 2000 个字符")
        if len(origin) > 200:
            raise ValueError("出处不能超过 200 个字符")
        if len(year) > 32:
            raise ValueError("年份不能超过 32 个字符")
        if len(usage) > 4000:
            raise ValueError("用法不能超过 4000 个字符")
        if len(other) > 4000:
            raise ValueError("补充说明不能超过 4000 个字符")
        if len(tag_list) > 20:
            raise ValueError("标签最多 20 个")
        if len(alias_list) > 20:
            raise ValueError("别名最多 20 个")
        if len(keyword_list) > 20:
            raise ValueError("关键词最多 20 个")
        if len(evidence_list) > 10:
            raise ValueError("证据链接最多 10 个")
        if len(category) > 32:
            raise ValueError("分区名不能超过 32 个字符")
        if len(work) > 64:
            raise ValueError("作品名不能超过 64 个字符")
        tags_str = ",".join(tag_list)
        aliases_str = ",".join(alias_list)
        keywords_str = ",".join(keyword_list)
        evidence_str = json.dumps(evidence_list, ensure_ascii=False)
        enabled_int = 1 if enabled else 0
        now = time.time()
        with self._db_lock:
            if id is None:
                self._assert_free_key(key, None)
                self._conn.execute(
                    "DELETE FROM meme_hidden WHERE term_key = ?", (key,)
                )
                cur = self._conn.execute(
                    """
                    INSERT INTO memes(term, term_key, meaning, origin, year, tags,
                                      usage, other, aliases, keywords, category, work,
                                      evidence, safety, enabled, source, updated_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'manual',?)
                    """,
                    (term, key, meaning, origin, year, tags_str, usage, other,
                     aliases_str, keywords_str, category, work, evidence_str, safety,
                     enabled_int, now),
                )
                self._conn.commit()
                rid = int(cur.lastrowid)
            else:
                rid = int(id)
                row = self._conn.execute(
                    "SELECT * FROM memes WHERE id = ?", (rid,)
                ).fetchone()
                if not row:
                    raise ValueError("词条不存在或已被删除")
                old_key = row["term_key"]
                if key != old_key:
                    self._assert_free_key(key, rid)
                    if old_key in self._bundled_index:
                        self._conn.execute(
                            "INSERT OR REPLACE INTO meme_hidden(term_key, hidden_at) VALUES (?,?)",
                            (old_key, now),
                        )
                    self._conn.execute(
                        "DELETE FROM meme_hidden WHERE term_key = ?", (key,)
                    )
                else:
                    self._conn.execute(
                        "DELETE FROM meme_hidden WHERE term_key = ?", (key,)
                    )
                self._conn.execute(
                    """
                    UPDATE memes
                       SET term=?, term_key=?, meaning=?, origin=?, year=?, tags=?,
                           usage=?, other=?, aliases=?, keywords=?, category=?, work=?,
                           evidence=?, safety=?, enabled=?, source='manual', updated_at=?
                     WHERE id=?
                    """,
                    (term, key, meaning, origin, year, tags_str, usage, other,
                     aliases_str, keywords_str, category, work, evidence_str, safety,
                     enabled_int, now, rid),
                )
                self._conn.commit()
        self._load_index()
        rec = self.panel_get(rid)
        if rec is None:
            raise ValueError("保存后读取失败")
        return rec

    def panel_delete(self, id: int) -> dict:
        with self._db_lock:
            row = self._conn.execute(
                "SELECT id, term, term_key FROM memes WHERE id = ?", (int(id),)
            ).fetchone()
            if not row:
                raise ValueError("词条不存在或已被删除")
            key = row["term_key"]
            is_builtin = key in self._bundled_index
            if is_builtin:
                self._conn.execute(
                    "INSERT OR REPLACE INTO meme_hidden(term_key, hidden_at) VALUES (?,?)",
                    (key, time.time()),
                )
            self._conn.execute("DELETE FROM memes WHERE id = ?", (int(id),))
            self._conn.commit()
        self._load_index()
        return {"term": row["term"], "hidden": is_builtin}

    def panel_restore(self, id: int | None = None, term: str = "") -> dict:
        key = ""
        with self._db_lock:
            if id is not None:
                row = self._conn.execute(
                    "SELECT term_key FROM memes WHERE id = ?", (int(id),)
                ).fetchone()
                if not row:
                    raise ValueError("词条不存在或已被删除")
                key = row["term_key"]
            if not key:
                key = _normalize(term)
            if not key or key not in self._bundled_index:
                raise ValueError("不是内置词条，无法恢复默认")
            b = self._bundled_index[key]
            now = time.time()
            self._conn.execute(
                "DELETE FROM meme_hidden WHERE term_key = ?", (key,)
            )
            row = self._conn.execute(
                "SELECT id FROM memes WHERE term_key = ?", (key,)
            ).fetchone()
            if row:
                rid = int(row["id"])
                self._conn.execute(
                    """
                    UPDATE memes
                       SET term=?, meaning=?, origin=?, year=?, tags=?,
                           usage=?, other=?, aliases=?, keywords=?, category=?, work=?,
                           evidence=?, safety=?, enabled=1, source='builtin', updated_at=?
                     WHERE id=?
                    """,
                    (b["term"], b["meaning"], b["origin"], b["year"], b["tags"],
                     b.get("usage", ""), b.get("other", ""), b.get("aliases", ""),
                     b.get("keywords", ""), b.get("category", "日常"), b.get("work", ""),
                     b.get("evidence", "[]"), b.get("safety", "safe"), now, rid),
                )
            else:
                cur = self._conn.execute(
                    """
                    INSERT INTO memes(term, term_key, meaning, origin, year, tags,
                                      usage, other, aliases, keywords, category, work,
                                      evidence, safety, enabled, source, updated_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,1,'builtin',?)
                    """,
                    (b["term"], key, b["meaning"], b["origin"], b["year"], b["tags"],
                     b.get("usage", ""), b.get("other", ""), b.get("aliases", ""),
                     b.get("keywords", ""), b.get("category", "日常"), b.get("work", ""),
                     b.get("evidence", "[]"), b.get("safety", "safe"), now),
                )
                rid = int(cur.lastrowid)
            self._conn.commit()
        self._load_index()
        rec = self.panel_get(rid)
        if rec is None:
            raise ValueError("恢复后读取失败")
        return rec

    def panel_restore_all_builtin(self) -> dict:
        now = time.time()
        updated = 0
        inserted = 0
        with self._db_lock:
            hidden_removed = self._conn.execute(
                "DELETE FROM meme_hidden"
            ).rowcount
            for key, b in self._bundled_index.items():
                row = self._conn.execute(
                    "SELECT id FROM memes WHERE term_key = ?", (key,)
                ).fetchone()
                if row:
                    self._conn.execute(
                        """
                        UPDATE memes
                           SET term=?, meaning=?, origin=?, year=?, tags=?,
                               usage=?, other=?, aliases=?, keywords=?, category=?, work=?,
                               evidence=?, safety=?, enabled=1, source='builtin', updated_at=?
                         WHERE id=?
                        """,
                        (b["term"], b["meaning"], b["origin"], b["year"], b["tags"],
                         b.get("usage", ""), b.get("other", ""), b.get("aliases", ""),
                         b.get("keywords", ""), b.get("category", "日常"), b.get("work", ""),
                         b.get("evidence", "[]"), b.get("safety", "safe"), now, row["id"]),
                    )
                    updated += 1
                else:
                    self._conn.execute(
                        """
                        INSERT OR IGNORE INTO memes
                            (term, term_key, meaning, origin, year, tags,
                             usage, other, aliases, keywords, category, work,
                             evidence, safety, enabled, source, updated_at)
                        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,1,'builtin',?)
                        """,
                        (b["term"], key, b["meaning"], b["origin"], b["year"], b["tags"],
                         b.get("usage", ""), b.get("other", ""), b.get("aliases", ""),
                         b.get("keywords", ""), b.get("category", "日常"), b.get("work", ""),
                         b.get("evidence", "[]"), b.get("safety", "safe"), now),
                    )
                    inserted += 1
            self._conn.commit()
        self._load_index()
        return {"updated": updated, "inserted": inserted, "hidden_removed": int(hidden_removed or 0)}

    # ------------------------------------------------------------ 分区 / 启用

    def get_sections(self) -> list[dict]:
        with self._db_lock:
            prefs = {
                str(r[0]): int(r[1])
                for r in self._conn.execute(
                    "SELECT section, enabled FROM meme_sections"
                )
            }
            counts = {
                str(r[0] or "日常"): int(r[1])
                for r in self._conn.execute(
                    """
                    SELECT m.category, COUNT(*) AS c
                      FROM memes m
                      LEFT JOIN meme_hidden h ON m.term_key = h.term_key
                     WHERE h.term_key IS NULL
                     GROUP BY m.category
                    """
                )
            }
        names = sorted(counts.keys(), key=lambda x: (-counts[x], x))
        return [
            {"name": n, "count": counts[n], "enabled": bool(prefs.get(n, 1))}
            for n in names
        ]

    def set_section_enabled(self, section: str, enabled: bool) -> dict:
        section = str(section or "").strip()
        if not section:
            raise ValueError("缺少分区名")
        with self._db_lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO meme_sections(section, enabled) VALUES (?,?)",
                (section, 1 if enabled else 0),
            )
            self._conn.commit()
        self._load_index()
        return {"section": section, "enabled": bool(enabled)}

    def set_enabled(self, rid: int, enabled: bool) -> dict:
        with self._db_lock:
            row = self._conn.execute(
                "SELECT id FROM memes WHERE id = ?", (int(rid),)
            ).fetchone()
            if not row:
                raise ValueError("词条不存在或已被删除")
            self._conn.execute(
                "UPDATE memes SET enabled = ? WHERE id = ?",
                (1 if enabled else 0, int(rid)),
            )
            self._conn.commit()
        self._load_index()
        return {"id": int(rid), "enabled": bool(enabled)}

    # ------------------------------------------------------------ 信息

    @property
    def total(self) -> int:
        return self._total

    @property
    def attribution(self) -> dict[str, Any]:
        return self._license_info


def _clean_with_pos(text: str) -> tuple[str, list[int]]:
    """清洗文本并记录每个保留字符在原文中的位置。

    这样单字梗判断「前后是否紧邻常用字」时，可以回到原文看真实邻居，
    而不是在剥离了标点的字符串上误判（「笑死，草」应算梗，不该被当成「死草」）。
    """
    chars: list[str] = []
    pos: list[int] = []
    for i, ch in enumerate(text):
        if _IGNORE_RE.match(ch):
            continue
        chars.append(ch)
        pos.append(i)
    return "".join(chars), pos


def _is_standalone(text: str, pos: int, boundary: set[int] | None = None) -> bool:
    """单字词条是否「独立成词」。

    规则：前后都不能紧邻常用字，否则视为普通用字而非梗。
    例：「草，这也行」里的「草」算梗；「太好了」里的「太」不算。
    连续相同单字（如「哈哈哈」）也允许。

    Args:
        text: 清洗后的文本
        pos: 单字在 text 中的下标
        boundary: 可选的「边界下标集合」—— 这些位置在原文中是标点/空白，
                  遇到它们即视为独立成词
    """
    if not text or pos < 0 or pos >= len(text):
        return False

    ch = text[pos]

    # 边界直接判定
    if boundary:
        if (pos - 1) in boundary or (pos + 1) in boundary:
            return True

    prev_ch = text[pos - 1] if pos > 0 else ""
    next_ch = text[pos + 1] if pos + 1 < len(text) else ""

    # 前后紧邻同一个字 → 视为强调/叠用，算梗
    if prev_ch == ch or next_ch == ch:
        return True
    # 前后紧邻常用字 → 普通用字
    if prev_ch and prev_ch in _COMMON_NEIGHBORS:
        return False
    if next_ch and next_ch in _COMMON_NEIGHBORS:
        return False
    return True


def _normalize(s: str) -> str:
    """归一化：去空白、去标点、转小写。"""
    return _IGNORE_RE.sub("", str(s or "")).strip().lower()


def _condense(text: str, max_chars: int) -> str:
    """把长文本压缩成一句适合注入的释义。

    词库里的释义本身就是 20-60 字的口语化句子，通常不需要压缩；
    只有从搜索结果拿到的长段落才需要截断。所以这里：
      1. 先清洗空白与百科式开头
      2. 若已足够短，直接返回
      3. 否则取靠前的完整句子，而不是「第一个带句号的片段」
    """
    if not text:
        return ""

    t = re.sub(r"\s+", " ", str(text)).strip()

    # 去掉常见的百科/新闻式开头
    t = re.sub(r"^[#\s]*一分钟了解[^ ]*\s*", "", t)
    t = re.sub(r"^[#\s]*", "", t)

    # 已经够短就直接用
    if len(t) <= max_chars:
        return t.strip("　 ，,。.！!？?")

    # 按句切分，取能装进 max_chars 的前若干句
    parts = re.split(r"(?<=[。！？!?])", t)
    out = ""
    for p in parts:
        p = p.strip()
        if not p:
            continue
        cand = (out + p) if out else p
        if len(cand) > max_chars:
            break
        out = cand

    if not out:
        # 单句就超长：硬截
        out = t[:max_chars]

    out = out.strip("　 ，,。.！!？?")
    if len(t) > len(out):
        out = out.rstrip("　 ，,。") + "…"
    return out
