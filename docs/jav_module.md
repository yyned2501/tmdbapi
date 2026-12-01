# JAV 番号接入模块（`modules/scrapers/jav/` + `modules/jav/` + `api/v1/jav_proxy.py`）

把 JAV 番号接到现有 TMDB `/3` 协议上，让只认 TMDB 的客户端（SA / Emby）能直接搜索、
刮削番号作品。**不写爬虫**，数据源是本机 `metatube-server`。

## 1. 职责划分

| 文件 | 职责 |
|---|---|
| `modules/scrapers/jav/settings.py` | 唯一配置读取入口（`[jav]` 段 + `_DEFAULTS` 兜底） |
| `modules/scrapers/jav/number.py` | 番号形态判定、归一化、降级候选、命中判定（零 IO 纯函数） |
| `modules/scrapers/jav/metatube_client.py` | 唯一 metatube HTTP 入口（搜索 / 详情 / 图片流） |
| `modules/scrapers/jav/id_map.py` | 番号 ↔ 整数 id 的前缀分块分配与反查（幂等） |
| `modules/jav/models.py` | 映射表 ORM 模型：`jav_prefix` / `jav_number` |
| `modules/scrapers/jav/payload.py` | metatube 元数据 → TMDB 响应结构映射 |
| `modules/scrapers/jav/service.py` | 编排：缓存、负缓存、单飞、降级候选、回退信号 |
| `api/v1/jav_proxy.py` | 图片路由 `/t/p/{size}/jav/{id}/{poster|backdrop}.jpg` |
| `api/v1/tmdb_proxy.py:_try_jav_result` | `/3` 入口分流点（**唯一侵入点**） |

## 2. 决策顺序（硬约束）

```
① 番号形态判定（本地正则，零 IO，非番号 → 直接走 ③，0 开销）
   └─ 番号 → ② metatube（search_timeout_seconds）
              ├─ 命中（number 归一化后精确等值）→ JAV 结果
              └─ 未命中 / 超时 / 5xx → ③ 官方 TMDB（结果与改动前逐字节一致）
```

- 番号形态的 query 即使 TMDB 之前 404 过，也**不能**被 TMDB 负缓存直接拦掉——JAV 分支先执行。
- metatube 网络故障**不写** JAV 负缓存（否则 1 小时内一直查不到）；只有「metatube 明确查不到」才写。
- `[jav] enabled=false` 时 `_try_jav_result` 第一步就返回 `None`，行为与未接入时完全一致。

## 3. 番号降级链（`number.candidate_numbers`）

| 输入 | 候选查询顺序 | 归一化结果 |
|---|---|---|
| `SSIS-001` | `SSIS-001` | `SSIS-001` |
| `1FFT-036` | `1FFT-036` → `FFT-036` | `FFT-036` |
| `1START-548` | `1START-548`（原样即命中） → `START-548` | `START-548` |
| `FC2-4802496` | `FC2-4802496` → `4802496` | `FC2-4802496` |
| `SSIS-001-4K` | `SSIS-001-4K` → `SSIS-001` | `SSIS-001` |

**必须先原样查、失败再清洗**：`1START-548` 原样能命中，先洗成 `START-548` 反而可能不命中。

命中判定用 `number` **精确等值**，不用 metatube 的模糊排序：`2012` / `300` / `9-1-1` 这类
误判影视在 metatube 上分别能返回 33~211 条模糊结果。

## 4. id 分配（`id_map.allocate`）

SA 的 `moviecache` / `tvcache` 是单列主键（rowid 别名），只收整数，所以番号必须映射成整数：

```sql
jav_prefix(prefix PK, base BIGINT UNIQUE, next_seq INT)
jav_number(number PK, tmdb_id BIGINT UNIQUE, provider, provider_id, cover_url)
```

- 号段起点 `id_segment_start=100_000_000`，每前缀一块 `id_segment_size=1_000_000`
- `SSIS-001 → 100000001`、`SSIS-002 → 100000002`、`ABP-477 → 101000001`
- 块 `base` 占用 id `(base, base+size]`；用满后自动扩段并打 WARN
- 幂等：`INSERT ... ON CONFLICT DO NOTHING` 后重查，同一番号永远同一 id

## 5. 公开函数

| 函数 | 参数 | 返回 |
|---|---|---|
| `jav_settings()` | — | `JavSettings`（frozen dataclass，缺失段落回落 `_DEFAULTS`） |
| `is_number_like(value)` | `str` | `bool` |
| `normalize(value)` | `str` | 大写、`_`→`-`、去空白、折叠连字符 |
| `candidate_numbers(value)` | `str` | `list[NumberCandidate(query, number)]`，非番号返回 `[]` |
| `match_item(items, numbers)` | `list[dict]`, `list[str]` | 命中项或 `None`（精确等值 + score 最高） |
| `metatube_client.search(query)` | `str` | `list[dict]`，未命中 `[]`；网络/5xx → `MetaTubeError` |
| `metatube_client.get_movie(provider, provider_id)` | `str`, `str` | `dict` 或 `None` |
| `metatube_client.stream_image(kind, provider, provider_id, cover_url)` | 见上 | 异步上下文管理器，产出 `httpx.Response` |
| `id_map.allocate(db, *, number, provider, provider_id, cover_url)` | `AsyncSession` + kw | `int` |
| `id_map.get_by_tmdb_id(db, tmdb_id)` / `get_by_number(db, number)` | `AsyncSession`, 键 | `JavNumber` 或 `None` |
| `service.search(db, raw_query)` | `AsyncSession`, `str` | TMDB 搜索响应 `dict`，或 `None`（回退 TMDB） |
| `service.detail(db, token)` | `AsyncSession`, `str` | TMDB 电影对象 `dict`，或 `None`（回退 TMDB） |

## 6. 图片代理

`/t/p/{size}/jav/{tmdb_id}/{poster|backdrop}.jpg`

- `poster` → metatube `/v1/images/primary/...`（竖版 978×1468）
- `backdrop` → metatube `/v1/images/thumb/...`（横版 2184×1228）
- **必须带 `?url=<cover_url>`**，裸请求可能拿不到图；`cover_url` 从 `jav_number` 反查
- 流式转发（不用 302，SA 是否跟随跳转未验证）；响应带 `Cache-Control: public, max-age=604800`
- HEAD 只回响应头（`curl -sI` 可用），GET 回完整图片
- 路径不匹配 `/jav/{整数}/{poster|backdrop}.jpg`、映射不存在、上游非 200 → 404（不 500）

## 7. 缓存与单飞

| 用途 | 缓存 endpoint | 单飞 key |
|---|---|---|
| 搜索 | `jav:search` + `{query: 首个候选号}` | `jav:search:{number}` |
| 详情 | `jav:movie` + `{id: tmdb_id}` | `jav:movie:{tmdb_id}` |
| 负缓存 | `jav:neg` + `{number}` | — |

复用现有 `cache_service` 与 `tmdb_single_flight`，未新增单飞/缓存实现。`jav:` 前缀与 TMDB 缓存隔离。

## 8. 已知边界

- 素人 / FC2 一律按 `movie` 处理，不实现 TV 分支（`search/tv` 不接）。
- `title` 固定以（metatube 归一化后的）番号开头：SA 命名模板里 `{{ tmdbid }}` 是整数，
  番号只能靠 title 落进文件名。
- `genre_ids` 固定 `[18]`（剧情）：metatube 返回日文流派，无法映射 TMDB genre_id。
