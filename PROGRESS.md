# 任务: 加负缓存 (Negative Cache) + 404 收敛

## 目标
TMDB 返回 404 的资源会在有效期内跳过重复请求，减少无效 TMDB 调用和日志噪音。

## 步骤
- [x] 排查重复日志（确认不是 bug，正常双轨记录）
- [x] 读取所有受影响文件确认代码现状
- [x] Commit 1: PROGRESS.md + ARCHITECTURE.md 文档先行
- [x] Commit 2: config/default.toml + config.example.toml 加负缓存配置
- [x] Commit 3: models.py `is_negative` 字段 + 迁移脚本
- [x] Commit 4: cache_service.py 负缓存 get/set 逻辑
- [x] Commit 5: tmdb_proxy.py 404 时写负缓存 / 负缓存命中直接返回
- [x] Commit 6: 运行测试验证（1 passed）

## 风险/注意
- cache_service._is_valid_response() 会拦截 404 响应体(success=false)，负缓存写入前需跳过验证
- 负缓存 TTL 独立配置，不混用 cleanup_cache_hours

---

# 任务: P0 修复 — 导入修复 + 负缓存测试 + 日志脱敏 + 烟测

## 目标
修复 NEGATIVE_PLACEHOLDER 不可导入的阻塞问题，补充负缓存测试、日志脱敏、应用烟测。

## 步骤
- [x] Commit 1: 修复 NEGATIVE_PLACEHOLDER 导入 — 从类属性改为模块级 `_NegativePlaceholder` 不可变哨兵对象
- [x] Commit 2: 创建 `utils/sanitize.py` — `sanitize_params`(脱敏 dict 中的 api_key/token/access_token) + `sanitize_repr`(脱敏异常 repr 中 URL query 的秘密)
- [x] Commit 3: 从 tmdb_proxy.py 拆分后台同步逻辑到 `api/v1/sync_helper.py`(70 行)，满足 300 行约束
- [x] Commit 4: 在 tmdb_proxy.py 和 tmdb_client.py 中应用 sanitize 函数，修复 300 行约束
- [x] Commit 5: 写测试 — test_imports.py(3 个)、test_sanitize.py(11 个)、test_negative_cache.py(9 个)
- [x] Commit 6: 运行 pytest — 25 passed（含应用导入与 FastAPI 生命周期烟测）

## 风险/注意
- 应用模块导入和最小 FastAPI 生命周期均已自动化验证
- `tmdb_client.py` 的异常分类已拆到 `core/tmdb_errors.py`，生产源文件满足 300 行限制