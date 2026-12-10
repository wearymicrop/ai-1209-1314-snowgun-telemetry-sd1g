# 系统设计文档 · snowgun-opt

## 1. 背景与核心约束

高山滑雪场在多条雪道同步作业时，造雪枪遥测数据按微批异步到达，常伴随停枪空位、传感器缺失哨兵、未来时间戳脏数据、冻堵异常雪道分片以及策略代次切换。`snowgun-opt` 采用纯 Python 3.11 标准库构建确定性喷嘴构型优选与微批梯度累积引擎，消除批大小与记录顺序引发的排序抖动。

## 2. 数值表示与批不变流水线

```text
Multi-Piste Telemetry Stream
        │
        ▼
[slope_intake]    ── 停枪空位掩码 / 截止窗裁剪 / 规范去重 ──► MaskedSlopeChunk
        │
        ▼
[wetbulb_scale]   ── 二进制尾数对齐整数矩 / 10^12 刻度量化 ──► ScaledNozzleBatch
        │
        ▼
[nozzle_reduce]   ── 整数刻度点积 / 雪道分片结合律归并 / 规范平局裁决 ──► NozzleReductionOutput
        │
        ├──► [ice_guard] ── 冻堵雪道降权拦截 / 临界湿球构型保留 ──► GuardedConfigResult
        │                                                               │
        ▼                                                               ▼
[spray_accum]     ── 整数刻度微批梯度累积 / 权重衰减步进 ──► [resort_store (SQLite WAL)]
        │
        ▼
[config_reconcile] ── 构型对账 / 五态定点数回放 / O(N) 性能基准
```

核心数值设计要点：
1. **二进制指数对齐矩估计**：在 `wetbulb_scale` 中将每个有限浮点数分解为精确尾数与二进制指数，在统一最小指数网格上做纯整数锚点差分统计，从根源避免大偏移相消及极端尺度（`1e120` / `1e-120`）上下溢。
2. **整数刻度归约**：在 `nozzle_reduce` 与 `spray_accum` 中，所有评分、残差与梯度分子均在 `10^12` 整数刻度下累加，利用整数加法的严格结合律与交换律保障单条、微批、整批、乱序、空位填充五态完全等价。
3. **临界湿球工况保护**：`ice_guard` 在对高冻堵均值雪道实施降权或拦截时，显式识别位于 `-2.5°C ~ -0.5°C` 临界湿球区且单枪冻堵风险受控的有效构型，避免暖边际工况被当作离群点误删。

## 3. 状态持久化与回滚机制

`resort_store` 通过 SQLite WAL 与显式 `BEGIN IMMEDIATE` 事务维护策略代次 `policy_gen` 与权重快照代次 `epoch_seq`：
- **幂等重放**：相同 `idem_key` 重复提交时直接返回缓存的 `ReplayReceipt`，不重复叠加梯度步进。
- **乐观锁冲突自愈**：若 `save_snapshot` 校验 `expected_epoch` 失败抛出 `OptimisticVersionMismatch`，`SnowgunOptimizationEngine` 立即将内存累积器恢复到最后已提交快照，杜绝未提交脏权重泄漏。
- **代次切换与回滚**：`transition_generation` 与 `rollback_epoch` 均强制清空未刷盘梯度缓冲，确保历史代次或回滚前残留状态不污染后续计算。

## 4. 二阶段演进边界

1. **存储介质替换边界（`resort_store`）**：策略目录、权重快照与回滚日志通过 `ResortStateStore` 与不可变契约对象解耦，二阶段可平滑接入集群级事务存储而无需修改算法层。
2. **气象特征扩展边界（`wetbulb_scale` / `nozzle_reduce`）**：传感器特征轴、哨兵值与初始系数由策略配置驱动，二阶段引入风速矢量或雪质密度传感器时可通过新增 `policy_gen` 完成灰度演进。
3. **多雪场并行归约边界（`nozzle_reduce` / `http_api`）**：`FixedPointNozzleReducer.merge_outputs` 与 `WetbulbFeatureScaler.merge_boxes` 均满足结合律，二阶段可按雪道分区部署多进程归约节点并由聚合路由统一汇合。

## 5. 复测权威化、全缺测补值与极端读数取舍（硬化修订）

### 5.1 同枪最新有效复测权威

`slope_intake.normalize_stream` 先完成停枪空位/空编号、禁用雪道、截止时间窗三类掩码，再对同一 `(piste_zone, gun_tag)` 的有效记录做规范去重：

- 胜出者为窗口内 `sample_ts` 最大的**有效**复测；时间戳相同（重复到达且载荷冲突）时按规范化载荷键 `(nozzle_ring, 各轴解析值, freeze_risk, snow_yield_label)` 字典序裁决，**不依赖输入下标或到达顺序**。
- 落选复测保留为 `DUPLICATE_GUN` 掩码行，保证一条输入对应一条输出、计数守恒；未来时间戳复测先被 `WINDOW_CLIPPED` 掩码，不会顶替窗口内的旧有效读数。
- 规范流只构造一次，`split_chunks`/`partition_chunk` 仅做偏移切片；因此 `batch_span`、乱序重排与分批/整批运行得到同一组胜出枪、同一时刻矩与同一权重步进（五态零 tick 漂移）。

### 5.2 整轴全缺测按生效策略补值

某特征轴在整批规范流中没有任何有效观测（全部为 `None`、非有限值或 `-888/-777` 哨兵）时，矩盒 `sample_n == 0`：

- 补值中心取**当前生效策略代次** `settings_map.fallback_means[axis]`（`WetbulbFeatureScaler.from_generation` 每次出榜按 `active_generation` 重新构造，代次切换与 `rollback_epoch` 后均使用恢复后的配置）。
- 该轴无批内方差，补值点即标准化中性中心，故 `z_ticks` 严格为 `0`（与“部分缺测按批均值插补”的既有契约一致），但补入的原始值（尤其 `wetbulb_c`）会进入 `ScaledNozzleVec.raw_wetbulb_c`、`/api/nozzle/rank` 的 `top_configs[].wetbulb_c` 与 `imputed_values`，并在响应 `imputation` 块给出逐轴状态与兜底值。
- 回滚后重跑同一规范流时，快照键的“代次+流哈希”可能与被置为 `REWOUND` 的旧行主键冲突；`ResortStateStore.save_snapshot` 对冲突键追加 `-rewindN` 消歧，保留审计历史且不阻断恢复配置后的新一轮出榜。

### 5.3 量级悬殊读数的系统取舍

极端读数面临两难：直接丢弃会漏掉真实严苛工况（如 `-38°C` 深寒、60 m 射程），照单全收又会让单个 `1e120 / 1e-120` 量级尖峰支配矩估计、压缩常态轴并使排位随复测波动。系统的取舍是**“枪位全保留 + 包络内照实 + 越界确定性缩尾”**（`wetbulb_scale.ExtremeValueGovernor`，策略块 `extreme_governance` 驱动，可按代次关闭或改界）：

1. 任何有效造雪枪/构型都不因极端值被删除（`dropped_guns = 0`，`retained_guns = active_guns`），极端枪仍在榜并保持极端方向；
2. 位于策略物理包络（默认湿球 `[-45, 6]°C`、水气压比 `[0.02, 2.5]`、孔径 `[0.4, 4.5] mm`、射程 `[4, 90] m`）之内的真实极端工况原样参与精确整数矩；
3. 越界尖峰在进入矩估计前被缩尾到最近包络边界，逐笔记录 `raw_value → governed_value` 与原因码（`PHYSICAL_ENVELOPE_LOWER/UPPER`），并在 `feature_governance` 响应块给出计数、逐轴统计、有界审计样本与中文 `rationale`；有调整时向 `opt_event_log` 写入 `EXTREME_VALUE_GOVERNED` 事件。

裁决只依赖策略代次常量与规范整批流，天然满足分批/乱序不变性；缩尾后的数值仍走原有的二进制指数对齐整数核，不引入浮点溢出或新的舍入路径。

### 5.4 归约复杂度与出榜性能

`FixedPointNozzleReducer.reduce_stream` 改为“分片整数归并雪道 shard + 收集全部枪项 + 全局只做一次规范排序定稿”，消除了旧实现顺序合并时每次 `merge_outputs → _finalize` 都对累计全量重新排序/重建名次的 `O(N·C·log N)` 病态（小 `batch_span`、多微批时尤为明显，`N=10000, span=1` 旧路径约 46 s）。新路径整体 `O(N log N)`，且最终排序键与整数聚合不变，排位序列、总分刻度与梯度总量逐 tick 等价；CLI `bench` 的出榜墙钟与 `tracemalloc` 峰值不高于原版基准。
