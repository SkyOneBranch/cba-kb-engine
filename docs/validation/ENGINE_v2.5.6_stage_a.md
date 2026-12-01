# Engine v2.5.6 · E1–E6 Stage A 验收规格

BASE_SHA `7db1f6910337632df229364c48c3f5fad71b522c`。远端 main 与 v2.5.5 解引用一致，附注标签对象为 `a1322b425050121e6c6285c2539bc2af6a4af1f8`。兼容基线含 #299 文件交接、#301 Collector 指针补充及 #303 公开简介投影。[基线](https://github.com/SkyOneBranch/cba-kb-engine/tree/7db1f6910337632df229364c48c3f5fad71b522c)

独立 Codex 会话 A 负责规格与合成验收。会话 B 自 Commit 2 起实现。Collector v0.7.6 文件协议仍需双方确认。本规格把 Engine 消费语义和合成测试向量固定下来，生产字段来源与真实兼容资格按下文另行取证。

## E1 · 入站与消费契约

入口 `cli.py: refresh-instance-shards` → `instance_refresh.refresh_instance_shards` → `pin_snapshot / verified_snapshot` → 暂存内适配与历史合并 → `build_person_card / build_club_panorama_card` → `build_multi_club_public_site / build_sharded_bundle` → 安全和内容门槛 → `publish_directory`。分片使用 `KnowledgeDataset.from_sharded_dir`，MCP 使用现有 ACL 投影。不能用仅写入 staging 或仅能重新加载原包来证明栏目接线。公开门户包括联盟首页、俱乐部首页及共享人物链接。

文件级输入沿用 [现行文件契约](../contracts/CROSS_REPO_DATA_HANDOFF.md)、[冻结 wire 规则](REQ-254_v2.5.4_frozen_spec.md)和[指针补充](REQ-254_Collector_Pointer_Addendum.md)。接收 `manifest.json` 的 `contract_version:"0.2.0"`、`batch_id:string`、`files_sha256:map<relative-posix-path, lowercase-sha256>`，或既有 `schema_version:"1"` 与 `files`。保持未版本化历史输入的旧语义。命名批次和受控 `current -> snapshots/<batch-id>` 一次解析并钉住。源字节散列、历史清单散列、Collector legacy canonical digest、Engine 分片 manifest digest 各自独立。原件文件按已知字节哈希验证，既有签名/信任配置判定来源。合成验收采用无网络本地可信输入。合同附加字段兼容，SHA 仅审计，不作跨仓运行时门槛。

### 字段到模型、栏目与查询

共同类型规则。对象文件须为 JSON 对象，JSONL 每行须为对象，旧 CSV 值按字段解释而非按列序。ID 为不透明字符串，历史数字型供应方 ID 可无损转成字符串，保留前导零。日期为 ISO 日期，时间为带时区 ISO 8601，归一化 UTC。赛季归一为 `YYYY-YYYY` 且后年为前一年加一。有效区间采用 `[valid_from,valid_to)`，空结束表示终点未知；版本公布点 `published_at`、事实发生、有效时间、已知时间分别记录。证据及 provenance 留在内部模型，公开只投射允许的安全链接和摘要。可选数值允许 null，未知不补零。以下 `org`、`person` 分别是稳定 `organization_id` 和 `person_uid`。

| 观察到的文件和字段 | 归一化键、范围及消费位置 | 权威、权限、失败处理 |
| --- | --- | --- |
| Collector v0.7.5 实包与 v0.7.5.1 发布代码 `registration_roster.jsonl`。字符串 `person_uid, organization_id, canonical_name, season, role, registration_type, provider_player_id, source_url, raw_sha256`；可选 `effective_at, published_at, status, birth_date, current_snapshot_evidence, identity_evidence_sha256`。类别 `DOMESTIC/FOREIGN/STAFF`；角色 `PLAYER` 或已映射工作人员角色，按原值保留出处。发布过的行可缺 `status`，旧语义默认 `REGISTERED`。 | 注册事实键 `(org,season,role,registration_type,person,effective_at or published_at,source_revision)`。国内转 `master_rows` 的 `player_uid,player,club_id,season,registration_status,source_url`，外援转 `foreign_rows` 的 `player_uid,player_zh/player_en,club,season,published_at,registration_status,source_url`；无确证别名时保留展示名，不猜语言、合同、号码或国籍。两者连接名册事实、俱乐部当季/往季栏、人物注册栏、分片 `get_club_roster/get_person_dossier`。STAFF 映为教练/职员任职。 | 只能按稳定 UID 或已核验的带供应方 ID 映射关联，空 `provider_player_id` 可用可信 UID；两个 ID 相斥、同名无映射或同有效时点互斥归属隔离。不接受非对象 JSONL，关键结构错误阻止受保护刷新。旧包注册无显式 visibility/rights 时，仅由已配置的权威注册来源及经授权的字段投影决定能否公开，来源未知则限制；生日、内部证据和定位符不随注册自动公开。 |
| 历史国内注册 CSV `*注册权威总表*.csv` 的 `record_key,season,club_id,club_official,player,contract_category,contract_term_official,registration_status,source_url,observed_until`，旧 `master_rows.{json,jsonl,csv}` 同类；历史外籍 CSV `*外籍球员注册*.csv` 的 `season,club,player_uid,provider_player_id,player_zh,player_en,published_at,registration_status,doc_id,source_url,raw_sha256`，旧 `foreign_rows.{json,jsonl,csv}` 同类。 | 沿用各自旧输入。兼有可信键时以规范注册粒度对齐，旧 `record_key/doc_id` 保留为源键。同人跨俱乐部和赛季是不同事实。对注册通知只可查询观察范围，不推断赛场出场。 | CSV 来源及现行权限规则继续生效；未知合同、未知赛季记录不能补满。旧快照没有权威完整声明。 |
| 历史 `club_season_roster_ledger.jsonl` 的 `person_uid,organization_id,season,role,status,movement_category` 或 `from_season,to_season,player_type,movement_bucket`；`registration_time_slices.jsonl` 的 `season,club,event_type,event_date,as_of_date,doc_id,source_url,raw_sha256`。 | 记录键 `(org,season,role,person,start,source_id)`；跨季移动项按原始 from/to 与经核验关联单独建键，不能把移动说明当注册。保留俱乐部两季中外援、离队/变更、人物历史及 MCP 带 `as_of` 的名册。 | 有效期与范围都未证实的旧行只供盘点；同日冲突不按输入顺序取胜。 |
| `organization_profiles.json.organizations[]` 的 `organization_id,canonical_name,short_name,aliases,cba_team_id,seasons`；历史 `clubs/<org>/club_pack.json` 和 `club_context.json`；历史参考资料中的 `source_title,source_url,source_locator` 与内部原件。 | 主体 ORG；栏目键 `(org,section,edition)`；参考键 `(org,document_kind,stable_document_id or normalized_source_url)`。俱乐部背景、历史简介、来源链接、俱乐部卡及适用 dossier。 | 只公开允许的标题、来源和链接。文字别名只帮助查找，不合并俱乐部。专有内部定位符及原件留内部。 |
| `person_registry.json.persons[]` 的 `person_uid,canonical_name,aliases,status,record_links[],role_tenures[]`；`identity_registry.json.record_links[]` 的 `record_key,player_uid,link_status`；`identity_links.jsonl` 与 unmerge ledger；`person_bio_profiles.json.profiles[]` 的 `person_uid,canonical_name,current_club_source,current_role,position,nationality,review_status,evidence_refs,provenance` 等。 | 人物档案键 `(person,section,field,edition or effective_at)`；身份映射键 `(external_system,external_id,person)`；任职键 `(person,org,role,season,valid_from)`，处理 `season` 或 `season_start/season_end`。共享人物页、名册链接和 `resolve_entity/get_person_dossier`。 | 状态和前置证据必须核验。解除身份应撤掉关联转入待判，保留有独立来源的档案。#303 继续保护公开简介中的散列、原件定位和嵌套内部摘要。 |
| 历史 `staff_snapshots.jsonl` / `team_staff_snapshots.jsonl` 的 `schema,competition,season,team_id,team_name,provider,provenance,rights,staff[]`，工作人员项 `listed_role_raw,name`，有 UID 时使用；旧模型亦可为平铺 `person_uid,person_name,organization_id,role`。 | 教练快照键 `(org,season,provider,source_revision)`，成员键追加 `(role,person or source_local_row_id)`。相同数据的两个别名文件去重。俱乐部教练组、人物教练任职及适用分片名册。 | 只有名称且无可靠映射时可保留来源所载显示文本，禁止自动链接到人物。保留同季不同有效期快照。 |
| v0.7.5.1 发布代码 `career_stats.jsonl` 与历史 `season_stats*.json*`，字段 `record_id,provider,provider_player_id,person_uid/player_uid,competition,season,match_type,scope,team_id,semantic_grain,metrics,provenance,rights`；比赛日志 `game_logs/*.json*` 另有 `game_id,game_date,opponent_team_id,supersedes_record_id`。 | 季统计语义键 `(person,competition,season,match_type,scope,team_id,semantic_grain)`，来源修订独立。比赛键 `(person,competition,season,game_id,team_id,semantic_grain)`。相同记录 ID 保留出处并按声明修订；`WHOLE_SEASON` 和 `TEAM_SPLIT` 保持各自粒度。人物统计/比赛页及 `query_stats_and_games`。 | 结构或身份不明时隔离；权限服从既有统计规则，不能混接同名球员。数值可精确为零或空；不同计量粒度不相加。 |
| `story_records.jsonl` 的 `story_id,title,occurred_season,occurred_date,published_at,canonical_source,deduped_reprints,participants[],organization_ids,visibility_policy,review_status`；`official_events.jsonl` 的 `event_id,revision_id,event_domain,season,occurred_date,known_time,source_url,raw_sha256,rights,visibility`。 | 键 `story_id` 与 `(event_id,revision_id)`；栏目引用键追加主体。故事来源与重印关系一并保留，事件不并入故事行。俱乐部/人物历史栏及 `query_official_events/verify_statement` 相关记录。 | 核验状态、主体、公开授权都须通过。重印用明确关系归因，禁止只按标题去重。内部逐字笔记不可公开。 |
| v0.7.5 `social_accounts.jsonl` 已观察到俱乐部台账 `organization_id,platform,status`；v0.7.5.1 发布代码确认可见 `profile_url,platform_uid,badge,verified_at,raw_sha256,reason`。平台 `DOUYIN/XHS`。台账状态 `VERIFIED,UNVERIFIED,NOT_FOUND,DOES_NOT_EXIST,UNAVAILABLE,PENDING_CONFIRMATION`；官方徽标 `OFFICIAL_CLUB_BLUE_V`。历史 `social_profiles.json.profiles[]` 有 `person_uid/organization_id,platform,account_status,operator_type,account_handle_or_id,clean_profile_url,verification_badge`。 | 槽位键 `(subject_kind,subject_id,platform)`，已核验账号键追加 `platform_uid`，另留有效区间。将 XHS 映为现有 XIAOHONGSHU；仅合格俱乐部账号可映 `HUMAN_VERIFIED/CLUB_OFFICIAL_BLUE_V`（上游 VERIFIED 不等于人工核验，内部保留原证明类型）。人物自身账户只在有主体和权利证据时使用对应标记。俱乐部和人物社媒栏目、dossier 适用公开投影。 | `VERIFIED` 同时要求主体匹配、平台合法 URL、徽标证据、核验时间及许可公开，允许名单清除追踪参数。旧历史使用审核过的白名单与当前撤权状态。非 VERIFIED 只作槽位与覆盖诊断。v0.7.6 人物账号 wire 和核验/权限枚举仍待确认，不能从 `social_focus.json.person_uids` 推断账号。 |
| 历史 `social_posts.jsonl` 的 `schema,platform,post_id,person_uid,organization_id,clean_post_url,published_at,status,epistemic_source_kind,summary_or_quote,transcript_human_confirmed,raw_sha256`。 | 键 `(platform,post_id)` 加已验证的主播/出品主体链接；有效时态按发布、撤回记录。人物动态、俱乐部动态、`verify_statement` 的自述匹配。 | 合法账号徽标与单条动态权限独立；待验、无主体或无权限均不进入公开内容。自述不是官方事实，未经确认的转录不公开。 |

版本或安全关键结构错误阻断，独立的不可归属/未知枚举行可以隔离并按域和原因计数。隔离若造成关键缺口，候选仍不能替代。任何原因码不得包含原始记录或路径。

## E2–E3 · 只读来源与处置

最新快照、授权的历史输入（可为一个或多个独立根）、有效已提交输出、撤销操作的目录和信任范围分别固定。输入不能和输出或候选重叠。`--history-dir` 为 Engine 本地可信历史输入参数，允许多次指定。只在候选暂存重组，不改名、不写原目录、不拷贝旧 HTML 作为新栏目。两季为 2025–2026 与 2026–2027，以显式观察时点为准。历史盘点覆盖两队国内/外援/教练、背景、参考、人物、季统计、日志、故事/关键事件、账号及动态，记录各域格式、权限和粒度。前后按字节复算；重复刷新内容键和处置结果一致，运行时刻或制品容器格式可不同。

| 状态 | 当前栏 | 历史/证据 | 原因码 |
| --- | --- | --- | --- |
| 本次文件/域未提供 | 上个有效断言仍适用则保留；从未证实则未知 | 继续从已授权来源读取 | `NOT_PROVIDED` |
| 增量 | 合并明确新增或修订，缺席无效 | 保留，按修订链去重 | `INCREMENTAL` |
| 不可用 | 维持已证状态并标记来源失效，不能推演现状 | 保留原截止点 | `UNAVAILABLE` |
| 未声明/范围外 | 默认无缺席效力，`coverage.json` 聚合或 `source_status` 不授予完整性 | 保留 | `UNDECLARED` / `OUT_OF_SCOPE` |
| 权威完整 | 只结束声明域、俱乐部、赛季、角色及类别范围内，于截止前缺席的当前关系 | 保留时态历史；显式完整的合法空集合可结束匹配状态 | `AUTHORITATIVE_ABSENCE` |
| 业务删除 | 以可验证的源撤回作用于指定源记录或修订 | 保留合规审计关联，公共事实仅在有其他独立有效证据时保留 | `SOURCE_DELETED` |
| 取消注册 | 截止其时点终止该人、队、赛季、角色、类别的当前注册；同日歧义隔离 | 有权公开的注册史、此前任职、统计保留 | `REGISTRATION_CANCELLED` |
| 身份解除 | 移除特定外部 ID 与人的绑定，关联重新判定 | 其他有效身份及直接来源保留；复用现行 unmerge 三元组和时间规则 | `IDENTITY_UNMERGED` |
| 公开撤权/安全禁令 | 优先阻断相应记录、主体和渠道的公开，旧快照重放不得恢复 | 仅保留获准审计内容。与业务事实是否存在分别判断 | `PUBLIC_RIGHTS_REVOKED` / `SAFETY_BLOCK` |

覆盖声明验证域、俱乐部、赛季、角色、类别、有效截止、来源/权限，只有已授权发布者的具体范围取得缺席效力。合成验收使用受清单覆盖的 `coverage_scope.json`，schema `cba-kb.coverage-scope.v1`，`scopes[]` 对象及字段见测试。此为消费语义测试向量，v0.7.6 正式 wire 需要确认；未签认的真实扩展不得授予删除效力。撤权持久化在刷新事务之前/之外的可信记录中。合成向量用清单内的 `public_rights_revocations.jsonl`，schema `cba-kb.public-rights-revocation.v1`；每行含 `operation_id,domain,record_id,organization_id,channels[],operated_at,source_url,raw_sha256`。正式生产授权来源必须核验。旧批、重复批和中断恢复复用同一有效撤权，无证据的增权不覆盖已生效撤权。

## E4–E5 · 权限与粤深受保护栏目

| 表面 | 保护记录键与验证 | 合法变动 |
| --- | --- | --- |
| 广东与深圳首页及联盟入口 | ORG + 栏目 ID；当季/往季国内、外援、教练、背景、参考、故事/事件、官方账号/动态。穿过联盟入口和标记到正确球队、赛季、共享人物页。 | 有出处的更新；已核验的转会、当季结束或撤权；允许保持为空的栏目须展示未知/暂无资料。 |
| 人物页 | UID + 注册/任职、简介、季统计、比赛日志、故事参与、本人账号、动态及来源键。检查两季、归属、链接可达和标题/公开链接保真。 | 修订须关联旧键、来源与时态；只在权限收回等可审理由时移除旧的公开项。 |
| 分片与 MCP | 对相同稳定键核对俱乐部和人物归属、统计粒度、合法 URL；每次核查 public/club_media/club_scout/owner。 | 授权层有序投影；缺失或空 visibility 沿用内部规则，陌生值不可见，公开及媒体按各自明确权限。原件、凭证、私有 locator、内部摘要、内部证据散列均禁止进入公开产物。 |

代表人物固定样本采用真实基线收据中的角色槽位，私有盘点保留身份对应关系。S01 两季粤深转会国内球员，S02 深圳在册球员和已核验本人动态，S03 上季深圳外援和当季状态交叉，S04 深圳教练及任职，S05 广东仍有来源的统计/比赛日志球员，S06 有旧社媒的广东人物。两家俱乐部官方账号各自检查。合成样本为独立虚构身份，覆盖同名、国内、外援、上一季、非目标俱乐部。真实盘点与最终候选逐键结果保留在获准私有环境；历史收据计数只供对照。

每个旧受保护键必须有 `RETAINED, UPDATED, DEDUPED, WITHDRAWN, RESTRICTED` 或 `GAP`，新增为 `ADDED`。合法去重须给出每个旧键到仍存在的同粒度目标键、多对一关系、归并来源与原因。更新保留键或记录可复核继承关系。缺口不是合法撤回，旧有效关键键成为 `GAP` 则失格。私有候选的 `content_diff.json.records[]` 记录 `disposition,source_keys[],target_key,reason`；公开件仅带 `content.disposition_counts`。此规则也约束其他球队的内容归属与未知语义，广东和深圳内容不可向其他球队补齐。

## E6 · 替换与收据

构建候选、校验安全/内容、替换分三段。已有受保护输出时，坏包、必需历史输入不可读、旧基线摘要不匹配、安全违规、未解释关键缺口、断链或混包应在进入 `publish_directory` 之前拒绝。首次没有有效基线时可构建明确标记的独立候选，返回 `replacement.status=CANDIDATE_ONLY` / `reason=NO_PROTECTED_BASELINE`，不发放替代资格。权利撤回若影响旧输出，必须拒绝该范围继续公开或交付隔离/安全投影状态；受阻报告 `PUBLIC_SCOPE_BLOCKED`。原子目录兑换成功也不等于确认收据落盘。事务应记录意图与输入/旧目标/候选摘要，并在发布开始后的异常报告 `PUBLISH_RESULT_UNCONFIRMED`。新进程回读持久记录、目标和两个摘要，确认已生效、已保旧或待确认；确认后 `replacement.recovery.status=CONFIRMED`，以 `outcome=CANDIDATE_COMMITTED` 或 `PREVIOUS_RETAINED` 标记回读结论。未确认时禁止报告安全保旧或成功，不自动切换生产指针。

合成收据必填的结构如下。散列均小写 SHA-256；可缺的来源在 receipt 上用 null 和缺项 reason。输出散列用可重算的规范树索引（相对路径、排序、字节 SHA），排除收据自身及密钥。公开收据使用版本、状态、栏目/原因汇总和可信摘要；逐键表和输入路径只保存在获准私有收据。原始证据、凭证、内部定位符、未授权人物 ID 不得出现在可分享的诊断。

| 字段 | 内容 |
| --- | --- |
| `schema, engine_sha, contract_versions, run_id, utc_started, utc_finished, scope` | 版本、完整且可验证的 Engine SHA、已加载契约、执行与保护范围 |
| `inputs` | pinned batch ID、源 manifest SHA、Collector legacy digest、历史输入树 SHA、有效旧基线树 SHA 及输入前/后散列；跨仓 SHA 仅审计 |
| `outputs` | 候选及 readback 树 digest，门户/cards 子树、Engine 分片 manifest 散列、可选单包散列 |
| `security, content` | 权限各层、来源、脱敏、断链、关键缺口、合规撤回、去重的结果及可追踪原因 |
| `replacement` | qualifying 状态、理由、是否进入发布、阶段、旧/候选/回读摘要、recover 状态；候选中断时保留未确认的事务事实 |
| `outcomes` | `engineering,file_contract,real_import,content_fidelity,production_deployment,data_coverage,joint_e2e` 各自为 `PASS/FAIL/PENDING/NOT_APPLICABLE`，各有范围和证据 |

### 需求—测试—证据

| 需求 | Commit 1 合成验收 | 追加验收证据 |
| --- | --- | --- |
| E1 | Collector manifest/current 与国内/外援，经 CLI 到俱乐部/人物/分片真实入口；未知版本与保旧 | v0.7.6 新出包 schema、两仓确认的字段及真实批次收据 |
| E2 | 历史故事保留独立来源链接、历史输入字节不变、重复刷新无重复 | 两季全类别盘点、独立授权历史根及真实逐栏目/逐键对照 |
| E3 | 完整/增量/不可用/未声明的同俱乐部赛季矩阵、往季与同名、取消注册和历史重放 | 正式覆盖/撤权声明、真实身份解除回读和冲突收据 |
| E4 | 有权徽标与待验不公开，清洗 URL，真实分片 MCP 四级回读 | 人物账号/动态正式批次，与旧 #303 投影证据合并 |
| E5 | 丢失旧故事、合法合并去重及无关球队未知语义 | 私有粤深 S01–S06 和全部受保护栏目逐键表及内链核对 |
| E6 | 无基线、正常 CLI 坏业务包不得进入发布、目录置换后失败与恢复、撤权重放 | 正式受保护入口故障保旧、安全隔离、进程崩溃与重启证据 |

## 治理与接手

本次两个文档和一份新增独立验收测试按当前控制器路径分类为 T0。按会话适用 AGENTS 对新增验收取 T1，综合等级 T1。合成数据内嵌在新增测试中。受保护验收目录受 CODEOWNERS 约束。旧冻结资产、门禁、生产与依赖配置保持现有版本。本分支只承载规格及验收；Q1 用独立 Antigravity 对确切 Commit 1、红灯与风险审查。控制器当前校验 Bot PR 作者、exact HEAD 和测试完整性，mode2 的 Web freeze 评论解析已退役；如日后实际授权流程拒绝角色替代，保留其原回执交 Human。

B 接手前复核 Q1、strict、Commit 1 父提交和冻结散列，以及公开/私有输入的授权范围。实现从 Commit 2 起，先用现行消费链完成 E1–E6，再跑冻结用例、全量测试、敏感扫描、strict 与 required checks，PR 经 Bot Broker。后续功能变更如触及 T2 路径，按最高等级和 Human 审批。正式 v0.7.6 映射未确认时沿用可独立验证的合成/旧包部分并保留文件合同与联合 E2E 待验。已冻结断言的语义若需变更，返回 Stage A 定向 re-freeze。真实候选与正式切换权限由私有验收及后续生产流程决定。
