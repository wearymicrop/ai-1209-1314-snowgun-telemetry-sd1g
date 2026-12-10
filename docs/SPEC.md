# 契约与接口规范 · snowgun-opt

## 1. 造雪枪遥测输入契约（GunTelemetryRow）

| 字段名 | 类型 | 说明 | 边界规则 |
| --- | --- | --- | --- |
| `gun_tag` | `str` | 造雪枪唯一编号（如 `SG-N1-01`） | 为空时按停枪空位掩码跳过 |
| `piste_zone` | `str` | 所属雪道分区（如 `ZONE-NORTH-BOWL`） | 为空或属于禁用雪道时掩码跳过 |
| `nozzle_ring` | `str` | 喷嘴环构型规格（如 `ring-4x12`） | 缺省为 `std` |
| `sample_ts` | `int` | 遥测采样 Unix 时间戳（秒） | 超出 `[window_start_ts, window_end_ts]` 时截断 |
| `wetbulb_c` | `float \| None` | 湿球温度（℃） | 命中 `-888.0` / `-777.0` 或非有限值时跳过统计 |
| `water_air_ratio` | `float \| None` | 水气压比 | 支持极大/极小指数与大偏移无损归一化 |
| `nucleator_mm` | `float \| None` | 核子喷嘴孔径（mm） | 同上 |
| `plume_throw_m` | `float \| None` | 雾化射程（m） | 零方差常量轴直接输出 `0` 刻度 |
| `freeze_risk` | `float` | 喷嘴冻堵风险指标 `[0, 1]` | 驱动雪道降权/拦截及临界湿球保留判定 |
| `snow_yield_label` | `float` | 成雪质量目标分 | 用于定点数残差与梯度计算 |
| `idle_gun_slot` | `bool` | 停枪空位标记 | 为 `true` 时对统计分母与梯度贡献严格为 `0` |

## 2. SQLite WAL 持久化表结构（`resort_store`）

- `opt_policy_catalog`：`policy_gen (PK)`, `gen_seq`, `window_end_ts`, `coeffs_blob`, `settings_blob`, `active_flag`
- `opt_weight_snapshots`：`snap_key (PK)`, `policy_gen (FK)`, `epoch_seq`, `sample_total`, `ticks_blob`, `floats_blob`, `state_label`（`ACTIVE` / `REWOUND`）
- `opt_replay_keys`：`idem_key (PK)`, `snap_key`, `policy_gen`, `stream_hash`
- `opt_frozen_zones`：`row_id (PK)`, `piste_zone`, `policy_gen`, `alert_tag`, `avg_freeze_risk`, `gun_total`, `shielded_blob`
- `opt_rollback_journal`：`rollback_id (PK)`, `policy_gen`, `from_epoch`, `to_epoch`, `reason_note`
- `opt_event_log`：`seq_no (PK)`, `policy_gen`, `event_kind`, `payload_blob`

## 3. HTTP 接口契约

| 方法 | 路径 | 功能与参数 | 状态码 |
| --- | --- | --- | --- |
| `GET` | `/healthz` | 服务健康探针与当前 `policy_gen` | `200` |
| `GET` | `/routes` | 返回已注册端点清单 | `200` |
| `GET` | `/api/nozzle/state` | 返回当前 WAL 模式、活跃快照代次、冻堵警报数与回滚计数 | `200` |
| `POST` | `/api/nozzle/rank` | `{"telemetry": [...], "batch_span": 3, "idem_key": "...", "expected_epoch": 0}`，执行优选并持久化快照 | `200` / `400` / `409` |
| `POST` | `/api/nozzle/rollback` | `{"target_epoch": 1, "reason_note": "..."}`，回滚快照并同步重置内存状态 | `200` / `400` |
| `POST` | `/api/nozzle/policy` | `{"policy_gen": "alpine-gen2"}`，切换策略代次并清空挂起缓冲 | `200` / `400` |
| `POST` | `/api/nozzle/parity` | `{"telemetry": [...], "batch_span": 3}`，返回五态定点数对拍报告 | `200` / `400` |

## 4. CLI 规范

- `python3 -m snowgun_opt.cli demo [--batch-span N] [--policy-gen GEN]`
- `python3 -m snowgun_opt.cli bench [--items N] [--batches M]`
- `python3 -m snowgun_opt.cli fault-replay [--policy-gen GEN]`
- `python3 -m snowgun_opt.cli serve [--host 0.0.0.0] [--port 8000]`

## 5. 不变量验收标准

1. 五态模式（`single`、`micro`、`full`、`permuted`、`idle_padded`）的排序序列、总评分刻度与更新后系数刻度偏差均为 `0` tick。
2. 同分喷嘴构型严格按 `(piste_zone ASC, gun_tag ASC)` 确定性裁决。
3. 任意停枪空位或未来时间戳样本对统计分母、得分和梯度分子的贡献严格为 `0`。
4. 同一 `(piste_zone, gun_tag)` 存在多条窗口内复测时，排位入口只采用 `sample_ts` 最新的有效复测；选择结果与输入到达顺序、`batch_span` 无关，落选复测以 `DUPLICATE_GUN` 掩码留存并计入 `duplicate_total`。
5. 任一特征轴整批无有效观测时，按当前生效策略代次的 `fallback_means` 补值（响应 `imputation` 块可审计）；策略代次切换或 `rollback` 后，后续出榜与补值一律按恢复后的配置计算。
6. 极端读数治理遵循“枪位全保留、包络内照实、越界确定性缩尾”：`feature_governance.dropped_guns` 恒为 `0`，调整计数、逐轴统计、审计样本与 `rationale` 在响应中给出；治理结果同样满足分批/乱序一致。
7. 相同输入以任意 `batch_span` 分批或整批运行（含乱序），`top_configs` 的名次/标签/分数与 `updated_coeffs` 完全一致；`reduce_stream` 不得随微批数量产生二次复杂度退化。

## 6. `/api/nozzle/rank` 响应扩展字段（硬化后）

在既有 `top_configs`（每项新增 `imputed_axes`、`imputed_values`、`governed_axes`）之外，响应新增：

- `imputation`：`{policy_gen, strategy, fully_missing_axes[], fallback_values{axis}, axes{axis:{status, observed_n, fallback_mean}}}`。
- `feature_governance`：`{enabled, strategy, decision, rationale, adjusted_total, retained_guns, dropped_guns, axes{axis:{observed_n, adjusted_n, lower, upper}}, adjustments[<=100 条审计样本], adjustments_truncated}`。
