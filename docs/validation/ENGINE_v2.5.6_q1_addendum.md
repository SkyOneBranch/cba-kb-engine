# Engine v2.5.6 · Q1 定向补充验收

适用 BASE_SHA `7db1f6910337632df229364c48c3f5fad71b522c`，原规格与 Commit 1 `b6b164b3ffaca3185d9c49e894880a5c6630a756` 继续有效。此次补充绑定 独立 Antigravity 对 Commit 1 签发的 Q1 FAIL。补充只增加规范和合成验收。原验收、旧冻结资产和功能源码沿用原字节。补充后的 HEAD 需要独立复审；工程实现继续等待门禁。

## Q1-01 · 可重算的发布回执

`refresh_receipt.json` 版本为 `cba-kb.instance-refresh-receipt.v2`，CLI JSON 和落盘回执一致。沿用原测试约束的字段，新增以下验收命名。Engine SHA 来自可验证的构建身份，源码检出中的合成测试要求与 Git HEAD 一致。时间为 UTC，执行结束不得早于开始。

- `contract_versions.collector_snapshot` 记录输入实际合同版本。常规本地刷新使用 `scope.kind=LOCAL_REFRESH`，该执行范围自身不产生生产或真实联合认证。
- 树 SHA-256 输入为 UTF-8 编码的 JSON 对象，每个键为根内 POSIX 相对路径，值为文件字节的 SHA-256。JSON 键排序，紧凑分隔符 `,` 与 `:`，保留 Unicode，末尾无换行。输出索引排除自引用的根回执和任何在树外的密钥。此验收中的输入为无符号链接的树，外层 `current` 先解析为批次。受控路径的约束继续遵照现行文件契约。
- `inputs` 至少记录 `batch_id, source_manifest_sha256, source_tree_before_sha256, source_tree_after_sha256, prior_output_tree_sha256, history_tree_sha256`。缺历史时 `history_tree_sha256=null, history_reason=NOT_PROVIDED`。仅一历史根时，`history_tree_sha256, history_tree_before_sha256, history_tree_after_sha256` 同指该树。多根按原规格保持独立受控和输入摘要。
- `outputs.candidate_tree_sha256/readback_tree_sha256` 分别绑定候选与已提交读回的树，公开站与卡片分别为 `public_site_tree_sha256/cards_tree_sha256`，分片为实际 `shard_manifest_sha256`。仅生成分片的执行设置 `single_bundle_sha256=null`。
- 成功收据须含 `security.source_integrity/public_redaction` 及 `security.tier_checks` 的四级结果、`content.broken_links/critical_gaps` 和 `replacement.entered_publish/stage`。被验证的本地成功替换为 `CONFIRMED`。七项 `outcomes` 每项记录状态、范围及原因或证据。合成运行不能为真实导入、真实生产、实际数据覆盖或联合 E2E 签发 PASS。
- 公开回执和诊断禁止原始附件内容、私有目录或逐记录键明细。允许发布范围的空白收据字段按原规格标明原因。失败时使用稳定错误码，细节留私有诊断。

## Q1-02 · 失败当刻和重放时的撤权

用真实俱乐部页、共享人物页、已加载分片的 public `get_person_dossier` 先证明同一故事在三个入口可见。随后导入带可信且可验证撤权的清单批次，分别以无效业务行及候选审计失败触发拒绝。失败返回时检查现有公开路径与对外分片查询，撤权内容应已不可达。允许隔离公开根，或由公开读取入口输出已移除该记录的安全投影。单独写入状态码或标记文件不会令仍可公开读取的旧输出合格。重放旧批次后验证三个恢复运行的公开入口均继续排除撤权内容，失败诊断不暴露记录键或原件。此用例使用隔离输出，不执行实际生产下架。

## Q1-03 · 内容门槛及去重归因

- 从真实联盟首页解析并跟随俱乐部与共享人物相对链接。候选一旦出现缺失的内部页，`AUDIT_BROKEN_INTERNAL_LINKS` 应在进入 `publish_directory` 前终止。测试让原渲染器完成后才对候选注入断链，以验证边界是否检验实际输出。
- 对仍获授权且无合法处置记录的旧关键记录，源仍保有该记录但候选实际门户丢失标题和出处，也构成 `PROTECTED_CONTENT_GAP`，应在进入发布前拒绝。断链与缺口测试均重算旧树字节。
- 同一输入中具有同一已验证事件聚类键的两个故事，用原 CLI 归并并验证私有明细。要求原因 `SAME_EVENT_CLUSTER`、完整源键、可通过 public MCP 回读的目标键，以及旧有效出处。公开回执只带计数。跨独立历史根的归并仍由原用例验收。

## Q1-04 与 Q1-05 · 旧包与恢复

新增按 v0.7.5 字段形态且缺 `rights/visibility` 的合成权威注册。在受控本地信任范围中，公开名册保留获准注册字段，不公开生日，俱乐部、人物和 MCP dossier 均验证。原用例继续覆盖目录交换后恢复；补充用例在发布入口内、执行目录交换前退出，确认旧目标逐字节未动，并在新进程报告 `CONFIRMED/PREVIOUS_RETAINED`、回读旧树摘要。原回归绿灯继续保留。

本轮补充覆盖全部 P1 和 Q1-04 列出的两个优先边界，并加入 dossier 回读。Q1-04 其余边界维持原规格约束，仍需后续有针对性的测试与正式 wire 复核。实际字段、覆盖和撤权声明可信性、真实导入与联合 E2E 仍待授权证据。
