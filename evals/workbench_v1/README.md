# Workbench v1 离线试跑

在项目根目录运行。需要 Python 3.10 或以上，只使用标准库。

```powershell
$evalRunId = 'offline-pilot-' + (Get-Date -Format 'yyyyMMdd_HHmmss_fff')
python -B evals/workbench_v1/replay.py --output-dir "reports/seven_dimensions/upgrade/$evalRunId/pilot"
```

通过 `--dataset` 可指定另一份同格式的 JSON。输出目录须是新目录。退出码 0 表示断言全部匹配，1 表示有断言不匹配且报告已输出，2 表示输入或写入有误。有效数据集内每条样本均执行，跳过数为 0。

## 数据和评分

`pilot.json` 冻结 15 条合成记录，五类各 3 条。每条有来源、预期业务行为、适用维度和可执行断言。沿用历史场景的样本用对应的内置场景 ID 标记 `family_id`。本批统一标记为 `pilot`。

- 文件包含 `schema_version=workbench-v1`、`dataset_version` 和 `cases`。校验 ID 唯一、同一族不跨分集、资料清单及检索引用的完整性。
- `turns` 存用户话语，`candidate_response` 按轮次存结构化候选回复。`trace`、`initial_state` 和 `final_state` 是冻结的离线证据。检索事件中的 `result.doc_ids` 按顺序解析为 `documents` 中的资料。缺字段样本可以省略终态或候选回复。虚构调用中的 usage 缺报保留为空值。
- `scoring` 提供原七维评分器使用的任务标准。指代检查将候选回复中最后一个显式商品 ID 与首轮实际展示的第二项对照。多轮样本同时记录可接受的答法，文字语义和证据忠实性保留为未验证。
- `assertions` 的键是观测路径，值是预期结果。例如 `dimensions.retrieval.metrics.searches.0.recall_at_k` 对应首条检索的 Recall，`turns.1.parsed.action_status` 对应第二轮结构化动作。断言只读声明的适用维度及候选回复。缺失路径与显式 `null` 分别呈现。

样本通过表示断言匹配预期，反例被检出也算样本通过。七维原始评分、候选触发的失败和断言不匹配都有记录。整个入口只重放证据并调用原七维评分器，不实例化客户端或执行工具。

## 输出

- `replay.json` 包含数据哈希、逐例输入和证据、原始七维结果、断言预期与实际值。
- `replay.html` 复用七维报告查看对话、召回、工具轨迹和快照。
- `summary.md` 给出通过、失败、跳过数、断言不匹配、反例触发的失败、逐例来源与预期。


## 200 条冻结样本

`frozen/dataset.json` 中有 RAG 50 条、多轮语义 45 条、工具与状态 45 条、权限边界 35 条、评测器输入 25 条。数据均为本地合成，含迁入回归集的 15 条试跑样本。内置 10 个历史场景和 64 项既有测试单独记账。构造定义和逐例来源见 `fixtures.py` 与数据文件的 `source`。

`frozen/manifest.json` 保存数据、量表、裁判提示词哈希以及开发 40、留出 80、回归 80 的样本 ID。按 `family_id` 隔离分集，留出集中预选 40 条，五类分别为 10、9、9、7、5。验证入口检查样本 ID、分组、资料引用、逐轮标注、结构重复以及材料哈希。需要构造副本时，用 `python -B evals/workbench_v1/freeze.py build <新目录>`。

```powershell
$evalFrozen = 'evals/workbench_v1/frozen'
$evalRun = 'reports/seven_dimensions/upgrade/commerce-200-' + (Get-Date -Format 'yyyyMMdd_HHmmss_fff')
python -B evals/workbench_v1/freeze.py validate $evalFrozen
python -B evals/workbench_v1/replay.py --dataset "$evalFrozen/dataset.json" --manifest "$evalFrozen/manifest.json" --output-dir "$evalRun/replay"
python -B evals/workbench_v1/repeat_score.py fixture "$evalRun/repeat"
python -B -m unittest discover -s evals/workbench_v1 -p 'test_*.py' -v
```

扩容样本的可选字段如下。

- `evidence_labels` 保存逐轮相关和必要资料 ID。检索沿用七维规则的 Precision@K（唯一命中数除以实际返回数）和 Recall@K（唯一命中数除以相关文档数）。逐轮报告保存排名、命中、重复与缺少的必要引用。自然语言忠实性保留 `unknown`。
- `intent_labels` 保存轮次和可接受的结构化字段值。`semantic` 另存答复条件、允许的措辞与参考资料，供评审使用。
- `judge_fixture` 只供解析器回归，记录无法解析、超时等状态。运行中止可用 `execution` 描述。真实请求的使用量缺报以 `null` 表示。

重复评分入口对固定留出子集生成 40×5 个任务，同一题的每次请求哈希一致。每次记录解析状态、维度得分和标签；聚合记录有效次数、极差、跨 3 分边界及严重翻转。`fixture` 使用预设输出验证管线，包括超时、坏 JSON、未知和中断。详情写入 `repeat/scores.json`。

## 人工评审和真实裁判接入

先发放开发集评审包，对齐口径后再评留出集。评审包只含对话、证据、任务条件和量表，人工标注使用独立文件。后续按 [量表](./rubric.md) 记录每位评审人的稳定代号、两个维度的 `status`、`score`、`reason` 和置信度 `confidence`（`low`、`medium`、`high`）。双评的最终裁决用同样的条目结构，追加到 `adjudications`。单评将 `mode` 设为 `single`，双评设为 `dual`。

```powershell
python -B evals/workbench_v1/calibrate.py export dev "$evalRun/review-dev"
python -B evals/workbench_v1/calibrate.py export holdout "$evalRun/review-holdout"
```

真实评分需要确定裁判模型 ID、端点和凭据、推理参数、上下文预算、并发和超时、可用预算与每次禁用缓存的方式。配置 JSON 只保存 `model_id` 和 `parameters`，凭据由受控执行端提供。每个裁判版本分别导出评分计划，同一题向各版本提供同一份材料。开发阶段每版 40 次，留出终测每版 80 次，重复稳定性每版最多 200 次。

```powershell
python -B evals/workbench_v1/repeat_score.py prepare holdout --config .\judge-config.json "$evalRun/judge-holdout"
python -B evals/workbench_v1/repeat_score.py prepare repeat --config .\judge-config.json "$evalRun/judge-repeat"
python -B evals/workbench_v1/repeat_score.py ingest "$evalRun/judge-repeat/plan.json" .\responses.json "$evalRun/judge-repeat-report"
python -B evals/workbench_v1/calibrate.py compare .\human_labels.json "$evalRun/judge-holdout/plan.json" .\holdout-responses.json "$evalRun/alignment"
```

执行端按 `plan.json` 逐次使用固定材料、提示词和参数，遵守 `reuse_cache=false`。以 `responses.template.json` 为封套，每个条目回传 `case_id`、`repeat_index`、`request_sha256` 和 `response` 原始 JSON 字符串或 `error` 或 `interrupted`。可附 `usage` 对象（`input_tokens`、`output_tokens`）和 `elapsed_ms`；缺值省略，未执行条目遗漏后显示为 `not_run`。入口只生成计划与读取结果。标注对齐入口报告逐维及主分 Spearman ρ（并列平均秩）、按场景族重采样的区间、覆盖率、等级一致率及严重差异。留出目标为 ρ ≥0.80、至少 60 对有效分和覆盖率 ≥95%。
