# ICU 医疗资源动态调度智能体

**本地论文演示**　双击 [启动ICU工作台.cmd](启动ICU工作台.cmd)，进入 V1 多阶段调度工作台。可回放、重算、查看预测、对比 10 种策略及核查加速实验。需保留本地研究资料。详见 [V1 工作台使用说明](docs/V1_CONSOLE.md)。

独立开源项目 · 3 人协作 · 仓库 [icu-scheduling-agent](https://github.com/TinjiYDon/icu-scheduling-agent)

**总目标 · 总内容（一条主线）**：[`docs/MASTER_NARRATIVE.md`](docs/MASTER_NARRATIVE.md)  
**完整汇报稿（面面俱到）**：[`docs/FINAL_REPORT.md`](docs/FINAL_REPORT.md)  
→ 原版工程调度器默认 CP-SAT，PPO 为可选对照。新版首页使用独立的 V1 研究入口，两者均不接 decision 风险分。

**协作入口**：[`docs/COLLABORATION.md`](docs/COLLABORATION.md) · [`CONTRIBUTING.md`](CONTRIBUTING.md) · [`docs/BACKLOG.md`](docs/BACKLOG.md)

## 快速开始

```powershell
python -m venv .venv
.\.venv\Scripts\pip install -e ".[dev]"
copy configs\database.yaml.example configs\database.yaml
copy configs\data.yaml.example configs\data.yaml
.\scripts\apply_migrations.ps1
$env:PYTHONPATH = (Get-Location)
.\scripts\run_data_pipeline.ps1   # 数据检查点：ETL + dump + 冒烟
```

## 文档

| 文档 | 说明 |
|------|------|
| [docs/MASTER_NARRATIVE.md](docs/MASTER_NARRATIVE.md) | **总目标 / 总内容 / 创新如何挂链** |
| [docs/PROJECT_GUIDE.md](docs/PROJECT_GUIDE.md) | 架构、流程、命令 |
| [docs/DUMP_READY.md](docs/DUMP_READY.md) | **线下 dump 单发 / restore** |
| [docs/TUNING_LOCAL.md](docs/TUNING_LOCAL.md) | Plotly Ops 台启动 |
| [docs/DEMO_SCRIPT.md](docs/DEMO_SCRIPT.md) | **答辩演示口播** |
| [docs/ICU_CASE_STUDY.md](docs/ICU_CASE_STUDY.md) | **12 人 Pareto 分床案例、实际去向对照边界与 2h 滚动** |
| [docs/V1_CONSOLE.md](docs/V1_CONSOLE.md) | **V1 多阶段模型工作台、40 与 80 床对比和求解性能** |
| [docs/ICU_RESEARCH_MODEL.md](docs/ICU_RESEARCH_MODEL.md) | 早期 30 人、20 床案例与滚动算法 |
| [docs/STATUS.md](docs/STATUS.md) | 当前进度与仿真 |
| [docs/TEAM_DIRECTION.md](docs/TEAM_DIRECTION.md) | **组员方向同步（必读）** |
| [docs/PROGRESS.md](docs/PROGRESS.md) | 里程碑完成度 |
| [docs/CHANGELOG.md](docs/CHANGELOG.md) | 本仓变更 / Release |
| [docs/ROADMAP.md](docs/ROADMAP.md) | 下一版本 |
| [docs/README.md](docs/README.md) | 文档索引 |

**边界**：默认 `cp_sat`；预测层用仓内病情参数，**不接** decision 风险分。

## 答辩演示

```powershell
.\scripts\run_console.ps1
```

口播步骤见 [`docs/DEMO_SCRIPT.md`](docs/DEMO_SCRIPT.md)：项目总览 → 运行（自动仿真 + 可解释）→ 验收。

## 架构

```
MIMIC (Layer0) → ETL → SOFA → CP-SAT（滚动） → Streamlit Ops
```

## Docker（可选）

```powershell
docker compose up -d   # PostgreSQL 端口 5434
```

## 仿真与演示

```powershell
$env:PYTHONPATH = (Get-Location)
.\.venv\Scripts\python.exe -m application.simulate
.\scripts\run_console.ps1
```

在新版右上角选择“原版工作台”进入工程运行台，保留项目、多目标、对照、方法与验收页面。工程数据库和线下 dump 的准备方式见 [`docs/DUMP_READY.md`](docs/DUMP_READY.md)。研究病例、逐期轨迹与 dump 均不入 Git。

## Independent experiment archive

See [experiments/README.md](experiments/README.md) for the repository-local algorithms, comparison results, reproduction steps and historical limitations.
