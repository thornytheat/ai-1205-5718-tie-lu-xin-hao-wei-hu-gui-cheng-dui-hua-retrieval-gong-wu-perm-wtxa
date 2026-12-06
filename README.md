> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# railway_signal_rag · 铁路信号维护规程对话检索与工务权限失效引擎

基于 **Python 3.11 纯标准库**构建的铁路电务信号运维 RAG 检索引擎与权限-版本联动失效系统，覆盖 `ZPW-2000A`、`S700K`、`ZYJ7`、`CTCS-2/3`、`DS6-K5B` 等联锁/列控信号设备排障场景，提供纯后端 CLI 与 `ThreadingHTTPServer` JSON API，零第三方依赖，原生支持 `linux/arm64`（M 系列 Mac）与 `linux/amd64` 离线容器运行。

## 核心能力与架构

项目在 `src/railway_signal_rag/` 下划分为 7 个物理隔离的领域子包，由 `pipeline.py` 串联：

1. `interlock_turn_parser`：电务多轮故障对话指代消解与 NFKC/Emoji/全角字符精确字符及 UTF-8 字节偏移映射。
2. `depot_acl_pruner`：检索前铁路局/电务段/线别/密级确定性 ACL 裁剪（同优先序 `DENY > ALLOW`，规则顺序无关）。
3. `techrule_ttl_filter`：铁总技规修订链 `[effective_from, effective_to)` 半开区间过滤与重叠修订冲突隔离。
4. `signal_hybrid_ranker`：BM25 + 64 维特征哈希稠密语义 RRF/Z-Score 融合、相关性门控 IPS 曝光纠偏、稳定 LogSumExp 温度校准与 OOD 拒识。
5. `relay_span_verifier`：排障依据逐句溯源核验（原串字符偏移、UTF-8 字节偏移、SHA-256 摘要及 ACTIVE 状态核查）。
6. `rail_rule_versioner`：基于 SQLite WAL 的规程修订与 ACL 规则乐观锁版本管理（`row_version` CAS 拒绝陈旧提交）及跨模块缓存失效联动。
7. `signal_rag_journal`：排障凭证与缓存失效审计台账持久化、当前纪元零引用作废条文一致性对账与原子 JSON 清单导出；**接班凭证复查**——签发时固化每条引用条文的 `row_version/状态/时效窗/SHA-256` 签发绑定，复查按绑定逐条文裁决「可沿用 / 需换据」，晚到补证仅 append 留痕不改写原签发依据，复查跨越规程纪元的中途结论强制失效，同一 `recheck_id` 超时重试幂等不新增结论，回读时按当前纪元实时投影结论有效性。

详尽算法规格与陷阱映射见 [docs/SPEC.md](docs/SPEC.md)。

## 快速启动与验证

### 1. 运行完整单元测试（65 条测试）

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
# 或使用预置 pytest
/opt/py311/bin/pytest -q
```

### 2. 运行 CLI 演示与退化场景演练

```bash
PYTHONPATH=src python3 -m railway_signal_rag.cli demo
PYTHONPATH=src python3 -m railway_signal_rag.cli degraded
PYTHONPATH=src python3 -m railway_signal_rag.cli audit
```

### 2.1 交班凭证复查：签发 → 订正规程 → 回读结论

用现有 `sample_data/` 样本一键跑通验收闭环（10 项检查全部通过才以退出码 0 结束）：

```bash
PYTHONPATH=src python3 scripts/recheck_handover_scenario.py --state-dir /tmp/recheck-demo
# 或经 CLI 入口（人类可读检查清单 / --json 全量报告）
PYTHONPATH=src python3 -m railway_signal_rag.cli --state-dir /tmp/recheck-demo handover
PYTHONPATH=src python3 -m railway_signal_rag.cli --state-dir /tmp/recheck-demo --json handover
```

演练顺序与台账纪律：

1. 用 `DLG-ZPW-MULTITURN-01` 多轮样本签发凭证（引用 `TG-ZPW2000A-2024-R2` 等现行条文，并写入逐条文签发指纹绑定）；
2. 接班复查：全部绑定与现行条文一致 → `CARRY_FORWARD`（可沿用）；
3. 晚到补证（监测曲线导出）追加到 `voucher_evidence_supplements`，凭证引用、纪元哈希与绑定均不变；
4. 同一 `recheck_id` 超时重试返回同一 `conclusion_id`，结论表 `UNIQUE(recheck_id)` 保证不新增结论；
5. 先以旧纪元 `begin` 一次复查，再对 `TG-ZPW2000A-2024-R2` 提交**规程订正**（同 `rule_id` 替换原文 + 乐观锁 `row_version+1` + 纪元哈希前进），随后完成该复查 → 结论判 `STALE_DURING_REVIEW`、`valid=false`；
6. 按订正后纪元**回读原 CARRY_FORWARD 结论**：投影为当前无效、现行裁决 `RECHECK_REQUIRED`，订正条文检查态 `TEXT_CORRECTED`，而同单未变更的其他引用仍为 `UNCHANGED`（系统据此逐单/逐条判断哪些单子还能沿用，而非按原问题重新检索——重检可能命中订正后才适用的新依据）；
7. 在新纪元下用新 `recheck_id` 重新复查 → `RECHECK_REQUIRED`，须按订正后依据重新检索换据。

单票复查与补证也可单独调用：

```bash
# 对已签发凭证做幂等复查（--recheck-id 相同即超时重试，返回原结论）
PYTHONPATH=src python3 -m railway_signal_rag.cli recheck \
  --voucher-id VCH-xxxx --recheck-id RC-HANDOVER-1 --reviewer-id OP-BJN-202

# 追加晚到补证（不触碰原签发依据）
PYTHONPATH=src python3 -m railway_signal_rag.cli supplement \
  --voucher-id VCH-xxxx --submitter-id OP-BJN-101 \
  --kind MONITOR_CURVE_EXPORT --title "衰耗盘采样曲线补证"

# 规程订正（乐观锁 CAS；区别于 revoke 废止）
PYTHONPATH=src python3 -m railway_signal_rag.cli correct \
  --rule-id TG-ZPW2000A-2024-R2 --expected-version 1 \
  --new-text "订正后的条文原文……" --reason "2026 规程订正"
```

### 3. 启动标准库 HTTP JSON 服务

```bash
PYTHONPATH=src python3 -m railway_signal_rag.server --host 0.0.0.0 --port 8000
```

或使用 Docker Compose 一键启动（默认宿主机端口 `18618` 映射容器 `8000`）：

```bash
docker compose up --build
```

### 4. 核心 API 路由

| 方法 | 路径 | 用途 |
|---|---|---|
| `GET` | `/healthz` | 服务健康检查与当前 WAL 策略/修订纪元快照 |
| `GET` | `/routes` | JSON 路由清单 |
| `GET` | `/api/v1/signal/journal` | 查询排障凭证、失效联动记录、复查结论/补证及一致性对账结果 |
| `POST` | `/api/v1/signal/query` | 提交多轮信号故障追问并输出可溯源排障依据单（签发时写入条文绑定） |
| `POST` | `/api/v1/signal/acl/prune` | 预览指定站段凭证的检索前 ACL 裁剪结果 |
| `POST` | `/api/v1/signal/rules/mutate` | 乐观锁废止旧技规、**订正条文原文**或收紧站段 ACL 并触发下游缓存失效 |
| `POST` | `/api/v1/signal/recheck` | 对凭证发起交班复查（`recheck_id` 幂等，超时重试不新增结论） |
| `GET` | `/api/v1/signal/recheck?voucher_id=...` | 按当前纪元回读该单全部复查结论的有效性投影与现行沿用裁决 |
| `POST` | `/api/v1/signal/voucher-supplements` | 追加晚到补证记录（append-only，不改写原签发依据） |
| `POST` | `/api/v1/signal/handover-scenario` | 一键执行「现有样本签发 → 订正规程 → 回读结论」验收演练 |
| `POST` | `/api/v1/signal/degraded-check` | 运行 OOD 拒识、陈旧版本拒绝及废止失效传播验证 |

## 目录结构

```text
├── configs/signal_rag_defaults.json
├── docs/
│   └── SPEC.md
├── sample_data/
│   ├── depot_acl_policies.json
│   ├── interlock_fault_turns.json
│   └── signal_techrules_corpus.json
├── src/railway_signal_rag/
│   ├── core/signal_db.py
│   ├── interlock_turn_parser/
│   ├── depot_acl_pruner/
│   ├── techrule_ttl_filter/
│   ├── signal_hybrid_ranker/
│   ├── relay_span_verifier/
│   ├── rail_rule_versioner/
│   ├── signal_rag_journal/
│   │   ├── contracts.py
│   │   ├── rag_journal.py
│   │   ├── voucher_recheck.py
│   │   └── service.py
│   ├── pipeline.py
│   ├── cli.py
│   └── server.py
├── scripts/
│   ├── solo-dev.sh
│   └── recheck_handover_scenario.py
└── tests/
    ├── test_signal_rag_journal.py
    ├── test_voucher_recheck.py
    ├── test_handover_recheck_e2e.py
    └── test_end_to_end.py
```
