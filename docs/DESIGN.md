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
