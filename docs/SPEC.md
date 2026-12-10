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
