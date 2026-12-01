# 项目架构文档 (ARCHITECTURE.md)

## 1. 概述
本项目是一个基于 FastAPI 和 PostgreSQL 的媒体元数据管理后端，支持从 TMDB 和未来可能的 MDC (Metadata Collector) 获取数据。

## 2. 核心设计原则
- **统一入口**: 所有业务模块通过 `core` 包引用配置、日志和数据库。
- **强制成人内容解锁**: 在底层 `TMDBClient` 中硬编码 `include_adult=true`。
- **刮削器抽象 (Scraper Abstraction)**: 采用统一的 `BaseScraper` 接口，使系统能够轻松扩展新的元数据来源。
- **异步驱动**: 全栈异步实现，提升高并发下的性能。

## 3. 目录结构与职责
- `api/`: 接口层，定义 FastAPI 路由。
- `core/`: 核心层，包含配置加载、数据库连接、日志工具及底层 API 客户端。
- `modules/`: 业务逻辑层。
    - `media/`: 媒体元数据模型、Schema 及业务服务。
    - `scrapers/`: 刮削器实现（TMDB, MDC 预留）。
- `config/`: 配置层，存储 TOML 配置文件。

## 4. 数据流向
1. 用户发起 `GET /3/search/movie?query=xxx` (兼容 TMDB 格式) 请求。
2. `api/v1/tmdb_proxy.py` 拦截请求并生成缓存键。
3. **缓存检查**:
    - **命中新鲜缓存** (在 `prefer_cache_hours` 内): 直接返回缓存数据。
    - **命中过期缓存** (超过 `prefer_cache_hours` 但在 `cleanup_cache_hours` 内): 尝试请求 TMDB。
        - **TMDB 成功**: 更新缓存并返回新数据。
        - **TMDB 失败**: 回退使用过期缓存数据。
    - **缓存未命中/彻底过期**: 请求 TMDB。
        - **TMDB 成功**: 写入缓存并返回。
        - **TMDB 失败**: 返回错误响应。
4. **异步同步**: 请求成功后，异步触发 `media_service` 将结果持久化到 `media` 表。
5. 返回数据给用户。

## 4.1 负缓存 (Negative Cache)
- 当 TMDB 返回 `404 Not Found` 时，系统会写入一条标记为 `is_negative=true` 的缓存记录，并设置独立的 TTL（`negative_cache_ttl_hours`，默认 1 小时）。
- 负缓存生效期间（TTL 内），系统直接返回 `HTTPException(404)`，**不会发起实际的 TMDB 请求**。
- 负缓存过期后，重新允许请求 TMDB 获取最新数据。
- **目的**: 避免对已消失的媒体资源反复发起请求，减少 TMDB API 配额浪费和日志噪音。

## 5. 连接自愈与恢复策略
### 5.1 数据库自愈
- `core/database.py` 统一管理异步引擎、连接池和会话工厂。
- 异步引擎必须开启连接预检测（`pool_pre_ping=True`），在从连接池借出连接前先验证可用性。
- 连接池必须配置连接回收时间（`pool_recycle`），降低数据库或网络层重启后陈旧连接长期驻留的概率。
- 当出现 `sqlalchemy.exc.InterfaceError`、`DBAPIError`、`connection is closed` 等可恢复错误时，必须执行连接池失效回收（`engine.dispose()`）并重建后续连接。
- 请求链路与后台任务都必须通过统一的数据库自愈包装调用，避免只修复主请求、不修复后台同步。

### 5.2 TMDB HTTP 客户端自愈
- `core/tmdb_client.py` 统一管理 `httpx.AsyncClient` 单例及其代理配置。
- 当代理重启、连接池污染、远端连接中断时，客户端必须主动关闭旧实例并创建新实例。
- 对网络层可恢复异常允许有限重试 1~2 次，禁止无限重试。
- 日志必须记录 `endpoint`、异常类型、异常详情、当前是否启用代理，便于区分 TMDB 故障与代理故障。

### 5.3 API 层降级策略
- `api/v1/tmdb_proxy.py` 中缓存读取、TMDB 请求、缓存写回、后台同步必须解耦处理，不能因为单点失败导致整条链路硬失败。
- 当数据库短时不可用时，允许跳过缓存读写与后台同步，只要 TMDB 请求成功，仍应向调用方返回结果。
- 当 TMDB 请求失败且存在过期缓存时，必须继续使用 stale cache 兜底。
- 当数据库恢复后，首个成功请求应能自动恢复缓存读写与后台同步，无需手动重启服务。

### 5.4 启动与恢复行为
- `api/main.py` 在应用启动阶段除建表外，还必须执行显式数据库探活。
- 若数据库暂不可用，启动日志必须明确标记当前处于“降级运行”还是“阻止启动”模式。
- 是否允许数据库不可用时继续启动，应由配置控制，避免在不同部署环境中行为不一致。

## 6. TMDB API 兼容性
本项目通过 `/3` 前缀的路由实现了对官方 TMDB API 的部分兼容，包括：
- `GET /3/search/movie`: 搜索电影，返回标准 TMDB 搜索响应。
- `GET /3/movie/{id}`: 获取电影详情，返回标准 TMDB 电影对象。
这使得本项目可以直接作为自定义 TMDB API 代理供其他支持 TMDB 的应用使用。

此外：
- `GET /3/search/multi`: 走兜底路由；番号形态的 `query` 与 `search/movie` 同样接入 JAV 分支。
- `GET /t/p/{size}/jav/{id}/{poster|backdrop}.jpg`: JAV 图片流式代理（见 §8）。
- `GET /t/p/{size}/{file_path}`: 普通 TMDB 图片兜底代理（非 `jav/` 前缀）→ `https://image.tmdb.org/t/p/{size}/{file_path}`，见 §8.5。

## 7. 扩展 MDC 刮削器
若要添加 MDC 刮削能力：
1. 在 `modules/scrapers/mdc.py` 中实现 `search` 和 `get_detail` 方法。
2. 在 `modules/scrapers/__init__.py` 的 `SCRAPERS` 字典中注册。
3. 业务逻辑和 API 路由将自动支持 `scraper=mdc` 参数。

## 8. JAV 番号接入（`modules/scrapers/jav/` + `modules/jav/`）

番号作品在官方 TMDB 里要么查不到、要么被错误归档成普通电影，因此 `/3` 入口增加一处
**番号形态前置分流**；分流失败一律回退官方 TMDB，③ 分支逻辑不变。

### 8.1 引用拓扑

```
api/v1/tmdb_proxy.py:_proxy_request
  └─ _try_jav_result(endpoint, request, db)        ← 唯一侵入点
       ├─ search/movie | search/multi  → modules.scrapers.jav.service.search
       └─ movie/{id}                   → modules.scrapers.jav.service.detail
            ├─ modules.scrapers.jav.number      (纯函数：形态判定/归一化/候选/命中)
            ├─ modules.media.cache_service      (复用：正缓存 + 负缓存)
            ├─ core.single_flight               (复用：tmdb_single_flight)
            ├─ modules.scrapers.jav.id_map      → modules/jav/models.py (jav_prefix/jav_number)
            ├─ modules.scrapers.jav.metatube_client → metatube-server:20001
            └─ modules.scrapers.jav.payload     (metatube → TMDB schema)

api/v1/jav_proxy.py: /t/p/{size}/{path}
  ├─ 非 jav/ 前缀 → api/v1/image_proxy.serve_tmdb_image
  │    └─ core/tmdb_image_client（白名单校验 + 流式转发 image.tmdb.org，出口走 [proxy]）
  └─ jav/ 前缀 → id_map.get_by_tmdb_id → metatube_client.stream_image（流式转发，不 302）
```

### 8.2 决策顺序

```
① 番号形态判定（本地正则，非番号 → 直接 ③，零开销）
   └─ 番号 → ② metatube（超时 search_timeout_seconds）
              ├─ 命中 → JAV 结果
              └─ 未命中/超时/5xx → ③ 官方 TMDB
```

- 番号形态的 query **不得**被 TMDB 负缓存直接拦成 404：JAV 分支先于 TMDB 缓存判断执行。
- metatube 网络故障不写 JAV 负缓存，只有「明确查不到」才写（`jav:neg`）。
- `[jav] enabled=false` 时该分支第一步返回 `None`，全链路与未接入时一致。

### 8.3 id 分配

SA 的 `moviecache` / `tvcache` 是单列主键（rowid 别名），只接受整数，番号不能直接当 id。
`jav_prefix` / `jav_number` 两张表把番号映射到从 `id_segment_start`（默认 1e8）起、
每前缀一块 `id_segment_size`（默认 1e6）的整数号段，`SSIS-001 → 100000001`。

### 8.4 配置与文档

- 配置：`config/default.toml` 的 `[jav]` 段（同步 `config/config.example.toml`）
- 模块文档：`docs/jav_module.md`
- 建表脚本（幂等，可选，启动时 `create_all` 亦会建）：`scripts/create_jav_tables.py`

### 8.5 普通 TMDB 图片兜底转发（`api/v1/image_proxy.py` + `core/tmdb_image_client.py`）

SA 的 `tmdb_image_domain` 一旦指向本服务，同一路由下既有 JAV 海报（`jav/...`）也有普通
TMDB 海报（`yTapYDvTQgxKUdilCYXRrGfpofj.jpg`），后者必须原样转发，否则正常影视海报全 404。

```
GET /t/p/{size}/{file_path}
  ├─ file_path 以 jav/ 开头 → 8.1 的 metatube 分支（逻辑不变）
  └─ 其余 → image_proxy.serve_tmdb_image → core/tmdb_image_client.stream
             → https://image.tmdb.org/t/p/{size}/{file_path}
```

安全边界（这是「不做成开放代理」的硬约束）：

- `size` 白名单：`w45 w92 w154 w185 w300 w342 w500 w780 w1280 h632 original`，其余 404
- `file_path` 必须匹配 `^[A-Za-z0-9_\-/]+\.[A-Za-z]{2,5}$`，且显式拒绝 `..`、`//`、`\`、
  `:`、`@`、`?`、`#`、`%`、以 `/` 开头、以 `http` 开头、超长
- host 写死 `image.tmdb.org`，客户端只接受「已拼好的 URL」并二次校验 host，用户输入不可能成为 host
- 上游非 `image/*` 的 `Content-Type` 一律拒绝（404），防止被当通用下载器
- 不透传任何客户端 header（含 `Authorization`）
- 超时：连接 10s / 读 30s；不可达或上游 5xx → 502 并记 warning；上游 404 → 404
- 不读写 `api_cache`：图片走流式转发，任何结果都不进 JAV 的 `jav:neg` 键空间
- 出口走 `config.toml` 的 `[proxy]`（与 TMDB API 同源）；内网 metatube 图片走
  `metatube_client`，两套客户端互不共用，内网请求不会走外网代理
