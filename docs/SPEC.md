# 技术规格与数据契约（`docs/SPEC.md`）

## 1. 模块边界与有向无环依赖（DAG）

`railway_signal_rag` 采用 7 个物理隔离的功能子包，各子包仅通过 `contracts.py` 与 `service.py`（由 `__init__.py` 导出）对外暴露显式数据契约与公开方法；兄弟模块之间不互穿私有实现文件，由顶层编排层 `pipeline.py` 串联完整链路：

- `interlock_turn_parser`（无上游业务依赖）：输入 `TurnUtterance` 序列，输出 `ResolvedFaultQuery`（含 `TextSpan` 原始字符区间 `[char_start, char_end)` 与 UTF-8 字节区间 `[byte_start, byte_end)`）。
- `depot_acl_pruner`（无上游业务依赖）：输入 `DepotCredential` 与 `RuleClauseAccess` 列表，输出 `PruneReport`（含 `policy_epoch_hash` 与 `AclConflictRecord`）。
- `techrule_ttl_filter`（无上游业务依赖）：输入 `RuleRevisionRecord` 列表与 UTC 评估时刻 `as_of_utc`，输出 `TtlFilterResult`（含 `revision_epoch_hash` 与 `RevisionOverlapConflict`）。
- `signal_hybrid_ranker`（无上游业务依赖）：输入已裁剪且有效期的 `SignalCorpusDoc` 列表与 `RankingConfig`，输出 `HybridRankResponse`（含 `CalibrationAudit` 与 `ood_abstained`）。
- `relay_span_verifier`（无上游业务依赖）：输入 `GroundableClause` 与查询词元组，输出 `TroubleshootingBasisSheet`（含逐句 `VerifiedCitation` 与 `SpanMismatchDiagnostic`）。
- `rail_rule_versioner`（仅依赖 `core/signal_db.py`）：在 SQLite WAL 中维护 `tech_rules` 与 `acl_policies` 的 `row_version` 乐观锁与纪元快照 `PolicyEpochSnapshot`；`TECH_RULE` 变更支持废止（status/effective_to）与**订正**（`new_raw_text`/`new_title` 原文更正，同 `rule_id` 递增版本）。
- `signal_rag_journal`（仅依赖 `core/signal_db.py`）：持久化 `BasisSheetAuditRecord` 与 `InvalidationAuditRecord`，提供一致性对账与原子 JSON 清单导出；并在同一 WAL 库内维护凭证签发条文绑定 `voucher_citation_bindings`、晚到补证 `voucher_evidence_supplements`（append-only）、复查会话 `voucher_recheck_sessions` 与复查结论 `voucher_recheck_conclusions`（`UNIQUE(recheck_id)` 幂等），实现交班凭证复查裁决与回读时效投影（见第 4 节）。

## 2. 核心数学公式与数值容限

1. **NFKC 精确字符与 UTF-8 字节偏移映射**：
   对原串每个 Unicode 码位 $c_i$ 记录前缀 UTF-8 字节累计偏移 $B[i] = \sum_{j < i} |\text{utf8}(c_j)|$。规范化切片 $[n_s, n_e)$ 通过映射表还原至 $[i_s, i_e)$ 及字节区间 $[B[i_s], B[i_e])$，满足：
   $$\text{raw}[i_s:i_e] \equiv \text{raw\_bytes}[B[i_s]:B[i_e]].\text{decode}(\text{"utf-8"})$$

2. **站段 ACL 确定性优先级裁决**：
   对同一条文匹配的所有规则按元组 $(-\text{priority}, -\text{specificity}, \text{rule\_id})$ 排序，并在有效优先级冲突（$\text{priority}_{\text{deny}} \ge \text{priority}_{\text{allow}}$）时执行 `DENY` 覆写 `ALLOW`，同时强制条款域边界隔离（非 `ALL` 域必须与凭证局/段/线别一致且 `clause_rank <= cred_rank`）。

3. **技规半开区间与重叠仲裁**：
   条文在评估时刻 $t$ 有效当且仅当 $\text{status} = \text{ACTIVE}$、$t \ge \text{effective\_from}$ 且（$\text{effective\_to} = \text{None}$ 或 $t < \text{effective\_to}$）。同族活跃条文若满足 $\max(s_a, s_b) < \min(e_a, e_b)$ 则记为 `ERR_REVISION_OVERLAP` 并保留高修订号版本。

4. **混合检索 RRF / Z-Score 融合与 IPS 位置纠偏**：
   - RRF 模式：$\text{score}_{\text{rrf}}(d) = w_{\text{bm25}}\frac{1}{k + r_{\text{bm25}}(d)} + w_{\text{dense}}\frac{1}{k + r_{\text{dense}}(d)}$，对任意正定缩放 $\alpha \cdot \text{BM25}(d)$（$\alpha > 0$）保持排序严格不变。
   - Z-Score 模式：$z(x) = \text{clip}\!\left(\frac{x - \mu}{\max(\sigma, 10^{-12})}, -c, c\right)$。
   - IPS 纠偏：$\text{propensity}(r) = \max(p_{\min}, r^{-\eta})$，$w_{\text{ips}} = 1 / \text{propensity}(r)$，并通过相关性门控因子缩放历史点击增益，避免高曝光无关文档反超主题命中条款。

5. **数值稳定 LogSumExp、温度缩放与 ECE**：
   $$\text{LogSumExp}(x) = m + \log \sum_i \exp(x_i - m), \quad m = \max_i x_i$$
   $$p_i(T) = \frac{\exp(x_i / T - \text{LogSumExp}(x / T))}{\sum_j \exp(x_j / T - \text{LogSumExp}(x / T))}$$
   在极端输入 $x \in [-800, +800]$ 下相对 `decimal.Decimal`（精度 80 位）参考基线绝对误差小于 $10^{-6}$。
   期望校准误差（ECE）：$\text{ECE} = \sum_{b=1}^{B} \frac{|B_b|}{N} |\text{acc}(B_b) - \text{conf}(B_b)|$。

6. **OOD 拒识门限**：
   仅统计信息量词（双字切分及技术编码）词法重叠度 $\text{max\_lex}$ 与 64 维特征哈希余弦 $\text{max\_cos}$；当 $\text{max\_lex} < \text{ood\_min\_lex\_overlap}$ 且（$\text{max\_cos} < \text{ood\_min\_cosine}$ 或 $\max \text{BM25} < 0.5$）时触发 `ERR_OOD_NON_SIGNAL_QUERY`，`ood_abstained=True` 并返回空候选集。

## 3. 退化样本与错误原因码表

| 原因码 | 触发模块 | 含义 |
|---|---|---|
| `ERR_EMPTY_TURN` | `interlock_turn_parser` | 空输入或空轮次列表 |
| `ERR_CONTROL_CHAR_ONLY` | `interlock_turn_parser` | 仅包含零宽/控制/空白字符 |
| `WARN_COREF_UNRESOLVED` | `interlock_turn_parser` | 出现指示代词但无合法前文设备实体 |
| `ACL_DENY_CONFLICT_OVERRIDE` | `depot_acl_pruner` | ALLOW 与 DENY 同优先级或更高优先级冲突时 DENY 胜出 |
| `ERR_REVISION_OVERLAP` | `techrule_ttl_filter` | 同族多个 ACTIVE 修订有效窗口存在交集 |
| `ERR_MALFORMED_INTERVAL` | `techrule_ttl_filter` | `effective_to <= effective_from` 非法时间窗 |
| `ERR_OOD_NON_SIGNAL_QUERY` | `signal_hybrid_ranker` | 分布外非信号规程查询，触发安全拒识 |
| `ERR_NO_AUTHORIZED_ACTIVE_CLAUSES` | `signal_hybrid_ranker` | ACL 与 TTL 裁剪后可用候选文档数为 0 |
| `ERR_UTF8_OFFSET_MISMATCH` | `relay_span_verifier` | 引文 UTF-8 字节区间与原串字符区间不一致 |
| `ERR_SPAN_HASH_MISMATCH` | `relay_span_verifier` | 引文内容或 SHA-256 摘要被篡改 |
| `ERR_ABOLISHED_CLAUSE_CITED` | `relay_span_verifier` | 试图引用非 ACTIVE 状态条文 |
| `ERR_STALE_VERSION` | `rail_rule_versioner` | SQLite WAL 乐观锁拒绝陈旧 `expected_version` 写入 |
| `ERR_INVALID_CORRECTION_PAYLOAD` | `rail_rule_versioner` | 规程订正提交的 `new_raw_text` 为空白，提交前拒绝 |
| `RC_BASIS_UNCHANGED` | `signal_rag_journal` | 复查：该引用条文的版本/状态/时效窗/原文摘要与签发绑定完全一致 |
| `RC_CITATION_TEXT_CORRECTED` | `signal_rag_journal` | 复查：`rule_id` 未变但条文原文 SHA-256 已变（订正），原依据不得沿用 |
| `RC_CITATION_ROW_VERSION_CHANGED` | `signal_rag_journal` | 复查：条文行版本/状态/时效窗相对签发时变更 |
| `RC_CITATION_ABOLISHED` / `RC_CITATION_WINDOW_CLOSED` / `RC_CITATION_RULE_MISSING` | `signal_rag_journal` | 复查：引用条文已废止 / 半开窗口已关闭 / 现行台账不存在 |
| `RC_REVISION_EPOCH_CHANGED_DURING_REVIEW` / `RC_POLICY_EPOCH_CHANGED_DURING_REVIEW` | `signal_rag_journal` | 复查开始纪元与提交时纪元不一致（中途规程/ACL 更新），本次结论 `valid=False` |
| `RC_CONCLUSION_SUPERSEDED_AFTER_UPDATE` | `signal_rag_journal` | 回读：早先 `CARRY_FORWARD` 结论作出后纪元/依据已漂移，回读投影为当前无效 |
| `RC_SUPPLEMENT_APPENDED_BASIS_FROZEN` | `signal_rag_journal` | 复查时存在晚到补证；补证仅留痕，签发依据与裁决不被改写 |
| `RC_LEGACY_VOUCHER_EPOCH_DRIFT` | `signal_rag_journal` | 升级前凭证无逐条文绑定且纪元已前进，保守判定需重新复查 |

## 4. 交班凭证复查（Voucher Re-review）裁决契约

### 4.1 数据模型与不可变边界

- 签发瞬间，`pipeline` 对凭证 `cited_rule_ids` 的每一条写入 `CitationBasisBinding(voucher_id, rule_id, ordinal, row_version, revision_number, status, effective_from, effective_to, raw_text_sha256)`；`raw_text_sha256 = stable_sha256(rule.raw_text)`，与版本器纪元哈希（仅含 `rule_id/status/窗口/row_version`）互补，可捕获「同 `rule_id` 原文订正但纪元哈希亦因 `row_version+1` 前进」的全部漂移。
- `EvidenceSupplementRecord` 仅允许 `INSERT`（服务层不提供更新/删除），不回写 `rag_vouchers`、绑定表或结论表；复查结论只把补证 id 列表记入 `supplement_ids` 与信息码 `RC_SUPPLEMENT_APPENDED_BASIS_FROZEN`。
- `VoucherRecheckConclusion` 为 frozen 契约；同一 `recheck_id` 在 `voucher_recheck_conclusions` 上有 `UNIQUE` 约束。超时重试（无论 one-shot `recheck_voucher` 还是两阶段 `complete_voucher_recheck`）命中已提交结论时原样返回并置 `idempotent_replay=True`，不新增结论行。

### 4.2 沿用裁决（不重新检索）

复查**不按原问题重跑检索**：原问题重检可能命中订正后才适用的新条文，从而把新依据误当作原签发依据。裁决只比较冻结绑定与版本器当前 `CitationBasisState`：

1. 现行条文缺失 → `MISSING` / `RC_CITATION_RULE_MISSING`，不可沿用；
2. 现行状态 ∈ {`ABOLISHED`, `REVOKED`, `SUPERSEDED`} → `ABOLISHED`，不可沿用；
3. 评估时刻 `as_of >= current.effective_to`（半开区间右端）→ `WINDOW_CLOSED`，不可沿用；
4. `raw_text_sha256` 不同 → `TEXT_CORRECTED`（若 `row_version` 也变，附加 `RC_CITATION_ROW_VERSION_CHANGED`），不可沿用；
5. `row_version/revision_number/status/effective_from/effective_to` 任一不同 → `VERSION_CHANGED`，不可沿用；
6. 全部一致 → `UNCHANGED` / `RC_BASIS_UNCHANGED`。

凭证级裁决：全部引用检查 `UNCHANGED` 且无空单/中途纪元变更 → `CARRY_FORWARD(reusable=True, valid=True)`；存在不可沿用条文 → `RECHECK_REQUIRED(reusable=False, valid=True)`（「需换据」本身是有效结论）。全局纪元哈希因**无关条文**变更而前进时，只要本单绑定逐条一致仍判 `CARRY_FORWARD`——这是「系统判断哪些单子还能沿用」的逐单精度来源。

### 4.3 中途更新与回读失效

- 两阶段复查以 `begin_voucher_recheck` 固定 `start_*_epoch_hash`；`complete_voucher_recheck` 收到提交时刻的当前纪元。任一纪元与开始时不同，即认定复查途中发生规程/权限更新：结论强制 `verdict=STALE_DURING_REVIEW、valid=False、reusable=False`，并附 `RC_*_EPOCH_CHANGED_DURING_REVIEW`；该 `recheck_id` 的任何重试都只返回这条无效结论，必须用新 `recheck_id` 发起新复查。
- `read_voucher_recheck` 在回读时用**当前**纪元与当前条文状态对每条历史结论重新投影（`RecheckConclusionReadState`）：历史 `CARRY_FORWARD` 若遇依据漂移，`currently_valid=False、effective_verdict=RECHECK_REQUIRED` 并附加 `RC_CONCLUSION_SUPERSEDED_AFTER_UPDATE`；顶层 `VoucherRecheckReadback.carry_forward_allowed/effective_verdict` 永远是按现行依据计算的权威答案。历史结论行本身保持不可变审计痕迹。

### 4.4 验收闭环

`SignalRagEngine.run_handover_recheck_scenario()` 与 `scripts/recheck_handover_scenario.py` 使用 `sample_data/interlock_fault_turns.json` 的 `DLG-ZPW-MULTITURN-01`：签发（引用 `TG-ZPW2000A-2024-R2` 等）→ 复查 `CARRY_FORWARD` → 晚到补证 → 同 id 重试幂等 → 中途 `correct_rule` 订正 `TG-ZPW2000A-2024-R2` → 中途结论 `STALE_DURING_REVIEW` → 回读原结论失效且订正条文 `TEXT_CORRECTED`、未变更条文仍 `UNCHANGED` → 新纪元新复查 `RECHECK_REQUIRED`。对应回归测试为 `tests/test_voucher_recheck.py` 与 `tests/test_handover_recheck_e2e.py`。
