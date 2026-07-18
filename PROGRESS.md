# 任务: 加负缓存 (Negative Cache) + 404 收敛

## 目标
TMDB 返回 404 的资源会在有效期内跳过重复请求，减少无效 TMDB 调用和日志噪音。

## 步骤
- [x] 排查重复日志（确认不是 bug，正常双轨记录）
- [x] 读取所有受影响文件确认代码现状
- [ ] Commit 1: PROGRESS.md + ARCHITECTURE.md 文档先行
- [ ] Commit 2: config/default.toml + config.example.toml 加负缓存配置
- [ ] Commit 3: models.py `is_negative` 字段 + 迁移脚本
- [ ] Commit 4: cache_service.py 负缓存 get/set 逻辑
- [ ] Commit 5: tmdb_proxy.py 404 时写负缓存 / 负缓存命中直接返回
- [ ] Commit 6: 运行测试验证

## 风险/注意
- cache_service._is_valid_response() 会拦截 404 响应体(success=false)，负缓存写入前需跳过验证
- 负缓存 TTL 独立配置，不混用 cleanup_cache_hours