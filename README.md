> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# snowgun-opt · 高山滑雪造雪枪喷嘴雾化构型优选微批梯度累积与批不变引擎

面向高山雪场多雪道造雪枪喷嘴雾化构型优选场景的 Python 3.11 纯标准库批处理数值对齐服务。引擎基于 `10^12` 缩放定点数整数累加器与二进制指数规范缩放，实现多雪道微批梯度累积、停枪空位掩码、冻堵异常雪道拦截、临界湿球工况保留以及 SQLite WAL 乐观锁快照回滚。

## 快速开始（本机 Python 3.11 直跑）

项目无任何第三方依赖，可在本机 Python 3.11+ 环境直接运行测试与 CLI 诊断命令：

```bash
# 1. 执行 unittest 全量单测
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v

# 2. 执行 pytest 快速回归
PYTHONPATH=src pytest -q

# 3. 执行造雪构型优选演示、吞吐基准与故障回放
PYTHONPATH=src python3 -m snowgun_opt.cli demo --batch-span 3
PYTHONPATH=src python3 -m snowgun_opt.cli bench --items 400 --batches 8
PYTHONPATH=src python3 -m snowgun_opt.cli fault-replay
```

## 七模块物理隔离架构

全部业务模块遵循严格有向无环图（DAG：`resort_store -> slope_intake -> wetbulb_scale -> nozzle_reduce -> spray_accum -> ice_guard -> config_reconcile`）：

- `resort_store`：SQLite WAL 优选策略代次表、定点数权重快照、幂等重放键表、冻堵预警与回滚日志。
- `slope_intake`：多雪道工况遥测接入、停枪空位掩码、截止时间窗裁剪与规范去重。
- `wetbulb_scale`：湿球温度、水气压比、核子喷嘴孔径、雾化射程的版本化定点数缩放与极端指数防上下溢。
- `nozzle_reduce`：多雪道分片精排打分与梯度归约，基于 `10^12` 整数刻度和规范排序归并确保结合律等价。
- `spray_accum`：喷嘴构型权重微批梯度累积、权重衰减步进与策略代次隔离。
- `ice_guard`：冻堵高危雪道降权或阻断，同时对临界湿球区间（`-2.5°C ~ -0.5°C`）的稳定构型实施专项保留。
- `config_reconcile`：护栏前后排序对账、五态等价回放与 `O(N)` 吞吐/P95/内存基准。

## 关键工程特性

- **零漂移五态等价**：单条流、微批切分、整批运行、乱序重排与注入停枪空位五种模式输出完全一致的定点数刻度与排名序列。
- **最新有效复测权威**：同枪多条复测按窗口内最新 `sample_ts` 规范化裁决（等时间戳按规范载荷裁决），新复测立即反映到现有优选入口排位，且与到达顺序、`batch_span` 无关；落选复测以 `DUPLICATE_GUN` 掩码留痕。
- **全缺测策略补值与回滚一致**：任一指标整批缺测时采用当前生效策略代次的 `fallback_means` 补值并在 `imputation` 块审计；代次切换/回滚后按恢复配置计算，回滚后同流重跑通过快照键消歧避免主键冲突。
- **极端读数的显式取舍**：`ExtremeValueGovernor` 坚持“枪位全保留、物理包络内真实工况照收、越界尖峰确定性缩尾”，既不丢真实极端工况也不让量级尖峰支配排序；`feature_governance` 响应给出计数、逐轴统计、审计样本与中文理由，事件写入 SQLite。
- **极端尺度与退化轴保护**：大偏移输入（`1e9 + delta`）、极端量级（`1e120` / `1e-120`）以及恒定零方差维度均在纯整数指数域中安全归一；`reduce_stream` 单次定稿归约为 `O(N log N)`，多微批小跨度场景出榜时间与内存峰值不高于原版。
- **并发冲突与回滚无脏残留**：乐观锁冲突拒绝时同步还原内存权重；回滚到历史代次时彻底清空未提交梯度缓冲。
- 完整架构演进边界与数据契约请参阅 `docs/DESIGN.md` 与 `docs/SPEC.md`。

## HTTP 诊断服务与接口

本地启动标准库 `ThreadingHTTPServer` 服务：

```bash
PYTHONPATH=src python3 -m snowgun_opt.cli serve --host 127.0.0.1 --port 8000
```

公开端点：`GET /healthz`、`GET /routes`、`GET /api/nozzle/state`、`POST /api/nozzle/rank`、`POST /api/nozzle/rollback`、`POST /api/nozzle/policy`、`POST /api/nozzle/parity`。

## 可选容器部署

如需通过容器拉起单实例服务（宿主机端口 `18523` 映射至容器 `8000`）：

```bash
docker compose up -d --build
curl -s http://127.0.0.1:18523/healthz
docker compose down --remove-orphans
```
