# REQ-253 首次验收候选 · DRAFT / PRE_FREEZE

验收文件由 Codex 按项目要求编写。基线 `62b1ff3126d0d86c163480696ccda82a82f770ab`。本文件列出用例和候选接口，供首次冻结前核对。

| 项 | pytest 入口与预期 | 生产或待确认 |
| --- | --- | --- |
| ENG-253-01 · E01/E02 | `test_e01_*`、`test_e02_*`。六 ID 各用独立命名空间，DOB+队证、同名、同姓及冲突情况。CLI→加载→统计→刷新→分片→门户。鉴权撤销、追加审计、幂等和旧关系重导入。 | 双仓确认撤销版式、冲突处理及回滚时能看见的最新撤销代次。 |
| ENG-253-02 · E03 | `test_e03_*`。四域、hash 对应原件、错 hash、缺证、原件→档案/名册→核验→页、自述与官方证据随时间变化。 | 实际公告覆盖及来源分发权在 Stage D 取证。 |
| ENG-253-03 · E04 | `test_e04_filters_*`、`test_e04_event_*`、`test_e04_future_*`、`test_e04_ruleset_*`。UTC 排他日界/精确包含时刻、无已知时间、延迟、修订、时点身份、统计前过滤、缓存交错、规则事实。 | 真实来源的首次知悉证明和同一时点多版次坏数据处理。 |
| ENG-253-04 · E05/E07 | `test_e05_*` 用 20 队和 42 个活跃人物做结构检查。`bench_req253.py` 用 20 队和 502 名活跃人物跑 5 次刷新、10 次全分片新进程、100 次准备后切换。 | 两季实际集合、预索引实现、Oracle 硬件及生产性能验收另取证。 |
| ENG-253-05 · E06 | `test_e06_http_*`、`test_e06_real_stdio_*`、`test_e06_rejects_*`、`test_e06_event_visibility_*`、`test_e06_pagination_*`。HTTP 真实处理器、CLI stdio 子进程、七工具、参数严格、游标和四 ACL 标签。 | 现有六工具全部调用兼容仍由基线全量回归覆盖，两个真实客户端的请求耗时另计。 |
| ENG-253-06 · E02/E06/E07/E08 | `test_e06_demand_*`、`test_e07_*`、`test_e08_*` 和授权撤销。账本幂等，manifest/schema/hash/缺片失败保旧，单/多/全分片选择，真实刷新和并发读取看同一版本。 | Collector 消费游标/重试和回执 wire 格式、热切换跨进程的真实部署回读。 |
| ENG-253-07 · E08/E10 | `test_e08_*` 和 `test_e10_*` 仅证明合成刷新/切换和坏包冷启动失败。 | Oracle Japan、HTTPS、两客户端、ACL、真实供应批次、备份恢复需要 Production GO。 |
| ENG-253-08 · E09/E10 | `test_e09_*` 验真实评分器及 CLI。两 host 各 60/52 两套分开计分，验证四分类、HAR 和不足 60 题拒绝。 | 真实 B5 ≥60、旧 52 题可比、事实错误和越权为零、实际 R2 恢复及 Drive A v2.5.3-1 O(Δ) 由 Stage D 出证。 |

## 影响测试方法的候选决策

1. 身份解析继续走旧 `resolve_entity` query，候选格式 `<EXTERNAL_SYSTEM>:<EXTERNAL_ID>`。管理 CLI 候选 `identity-link --instance-dir DIR --link-file FILE` / `identity-unmerge --instance-dir DIR --link-id ID --reason CODE`。授权上下文由受部署控制、权限受限的 ACL 与进程凭证绑定。用户参数不能声明 owner，也不能用自建 ACL 自授。测试借本地合成 ACL 和环境占位凭证模拟受信边界，默认运行没有生产凭证。候选 audit 行命名 `link_id, reason, operated_at, actor_ref`。已撤销三元组不能靠改 link_id 复活。撤销生效后才进入的请求均用撤销视图。在飞请求处置仍须确定。
2. 导入合成原件位于 `evidence/<sha256>.txt`，加载核验实际字节。现有分片明确排除原始 `evidence/`，刷新阶段须验证并把可发布证据摘要/验证结果绑定至可信 manifest。原件不会随公共输出发布。事件候选字段新增 `revision_id` 和 `visibility`，同 `event_id` 在截止点前选有效版次。受限事件对低权限的计数、游标也不可见。冲突或撤回的编码细节及拒绝整包阈值需双边确认。
3. `query_official_events` 候选输出 `events`, `snapshot_version`, `next_cursor`, `effective_as_of`, `gap_count`。按 `occurred_date` 倒序，同日按 `event_id` 升序。`date_from/to` 按发生日期含边界。必须带主体、赛季或时间。日期型 as_of 的有效上界回显 UTC 次日 00:00，并在规格中注明该点排他。过时、换筛选或换权限的游标拒绝。独立 `resolve_entity(as_of=...)` 继续列可选，历史内部身份查询必须严格。规则草案在 `ruleset_versions.jsonl` 按知悉时间载入。
4. `demand_id` 与 `query_type` 是可消费账本的候选字段。继续兼容基线账本，消费者只能生成白名单工作。合成用例验证当前需求 ID 缺失，不断言尚未定案的回执 schema。20 队门户候选仅主动生成活跃窗口人物新页。既有合法历史页面或归档链接的兼容仍须保留。
5. 加载器候选对外可分别测 `prepare_candidate()` 和 `activate_candidate(server, candidate)`，保留 `maybe_reload()`。输入验证与新快照准备不计入 0.1 秒切换窗口。刷新和冷载暂以每个样本过阈值为准，p95 用于热切换。候选方法名、基准参考资源及阈值统计方式需在冻结时记明。B5 wire 兼容旧名称 `OVERCLAIMED_BEYOND_CITATION`，对外报告可简称 `OVERCLAIMED`。

基准工具和 pytest 都只消费 tmp 合成数据。`.test` 为保留域，测试不会联网或访问 Oracle、R2、Drive。Stage A 证据不替代 Q1/Q2，也不替代生产验收。无第三方依赖或治理改动。
