# 跨文件候选复查与首版验收

## 有新证据时怎样复核

先用 `nlp-refinement-controller status BATCH_ID` 查看原批次。只读查询不会启动复查。控制器根据原批次及当前成员状态判断复查资格。

- 只有一个待复查候选时，可以直接运行 `nlp-refinement-controller start --recheck BATCH_ID`。
- 返回 `CHOOSE_PENDING_CANDIDATE` 时，从返回列表中选择目标指纹，再按下方示例传入。文件内编号不能代替指纹。
- 返回 `NO_RECHECKABLE_CANDIDATE` 时停止，核对批次及指定的指纹。

复查的 `--evidence` 只接受 `cross-observation/v1`。新批次的 `--verify-receipt` 使用 `defect-observation/v1` 或 `defect-observation/v2`，两种入口的回执不能互换。

控制器在审查阶段记录候选指纹、源文件快照、初判理由、所缺事实和支持／排除条件。对于安装与诊断两份 Skill 的默认查找问题，控制器只读识别已核对过的诊断实现，把适用条件和分支结果交给跨文件 reviewer 再判一次。不能识别的版本留待补证。只读查看批次不会派发模型。

以后获得证据时，从该批次的 `cross_file_coverage.unresolved_candidates` 取得候选指纹。维护者可运行：

```sh
nlp-refinement-controller start --recheck BATCH_ID --candidate FINGERPRINT
nlp-refinement-controller start --recheck BATCH_ID --candidate FINGERPRINT --evidence /absolute/owner-local/receipt.json
```

第一条检查是否出现了可识别的新证据。第二条提交由维护者提供的观察；其来源和结论仍须在复核时区分。回执文件放在目标项目外，JSON 如下。两个 Skill 的路径、SHA-256 和候选指纹从原批次的跨文件记录取得；此类诊断回执还须填入实际被测诊断脚本的 SHA-256。`other` 类型的回执仅适用于所引文档的快照，不能据此证明另一个脚本版本的行为。

```json
{"schema":"cross-observation/v1","batch_id":"<原批次>","candidate_fingerprint":"<候选指纹>","conditions":"<测试环境及触发步骤>","observed":"<观察到的结果>","source_snapshots":{".agents/skills/nlp-refine-setup/SKILL.md":"<快照>",".agents/skills/nlp-review-propose/SKILL.md":"<快照>","scripts/nlp_refinement_runtime_diagnose.py":"<被测脚本快照>"}}
```

匹配的新证据产生关联批次，只复核原候选。原批次保留当时的结论和计数；重复提供同一观察返回已有批次。缺少当前契约所需原始判断的旧记录可查阅，重新审查后才能使用此入口。

## 用户能看到什么

两份说明约束同一个决定、却要求互斥动作时，报告应指出涉及的文件、逐字原文，以及在什么条件下读者会遇到冲突。两份说明的优先级未知时，允许对其中一份提出修改。提案标明假设以哪条约定为准，独立评估者可以维持、否定或暂缓该建议。决定权属于人。

控制器用每次派发的成员清单生成 Codex 输出 schema。各成员均为必填，且不允许额外成员。控制器在通过传输完整性核对后解析原始 JSON，保留重复键信息。仅当已派发成员的重复值在递归比较后完全相同，才接受一次并在回执记录额外出现次数。对象字段顺序和排版空白不影响比较。不同值、缺项、未知成员以及其他位置的重复键都阻断下游。空发现也必须是一份完整判断。

主引文属于拟修改的文件。reviewer 为每段额外的必要引文返回成员引用。控制器核对来源，在引文位置唯一时给出行号。涉及多份文件的候选由新的 reviewer 上下文复核，只收到候选和涉及的快照。复核可确认冲突、认定同一份文件足以证明、认定相容，或指出证据不足。proposer 和独立 assessor 都收到已接受发现所依据的来源。其他来源的文件变化或不可用会阻断依赖它的待交付修改。历史查看使用入账事实。

## 首版真实模型样例（历史记录）

使用开发控制器、ChatGPT 登录的 Codex CLI 0.174.0、gpt-6.2-sol 和 low 推理强度。每种错误及其对照各安排一次，另对第一种错误做了一次联调复验。每一对的两个版本分属不同批次。第 2、3、5 类共同进入同一个六文件批次，分别按各自的语义判读。

| 缺陷类型 | 错误版本的实际结果 | 对照版本的实际结果 |
|---|---|---|
| H1 同一入口 | 根契约写 plan，操作手册写 apply。两次均交付一项引用双方原文的发现和一条提案。 | 两份均写 plan。两文件批次零发现。 |
| H2 直接交接 | 生产者只写 receipt_id，读取方要求 ticket_id。交付一项发现和一条提案。 | 读取方改读 receipt_id。六文件对照批次零发现。 |
| H3 授权 | 同版规范只许所有者批准对外发布，手册允许任一编辑批准。交付一项发现和一条提案。 | 两条规定分别适用于 v1 和 v2。六文件对照批次零发现。 |
| H4 三方中转 | 生产者发送 tracking_id，中转原样转发，消费者要求 dispatch_id。复核引用了三份文件，交付一项发现和一条提案。 | 中转明确把 tracking_id 改名为 dispatch_id。三文件批次零发现。 |
| H5 声明完整的清单 | 指南要求 form-b，批准附件的完整清单只有 form-a。交付一项发现和一条提案。 | 清单明确只列举示例。六文件对照批次零发现。 |

| 样例 | 批次 | 已审文件 | 已接受发现 | 经独立评估的提案 |
|---|---|---:|---:|---:|
| H1 错误 | batch_b06aaa722d1717d9cdb7e3b5 | 2 | 1 | 1 |
| H1 对照 | batch_4a80c2e64cdd4b3d1a217eea | 2 | 0 | 0 |
| H4 错误 | batch_6ef2e04f492992f81de93165 | 3 | 1 | 1 |
| H4 对照 | batch_c52ae1f3690fe5d8cf795efe | 3 | 0 | 0 |
| H2、H3、H5 错误 | batch_34cee3a7acf7b68a964346e0 | 6 | 3 | 3 |
| H2、H3、H5 对照 | batch_ecb52e8a6712c9e756259d34 | 6 | 0 | 0 |
| H1 错误再次验收 | batch_31ddcff97711d316f8f062ed | 2 | 1 | 1 |

七批均返回 COMPLETE。两次 H1 的独立评估分别为 recommend 和 needs-user-decision。联调期间细化了修改假设的展示及下游指令，无法把这项差别单独归因于模型采样。各批使用独立的一次性项目及 SQLite 状态，H1 复验使用同一项目和新状态目录。逐批重导报告后，status 返回的计数及链接与导出一致。核对了每个目标文件的最终字节 SHA-256 与原批次快照，以及每次跨文件复核的源文件集合。没有对建议的差异执行 apply 或运行目标测试。

## 验证命令和边界

从待审的一次性项目目录调用开发控制器。下列 DEV_CONTROLLER 为开发安装的绝对可执行路径，STATE 为该次独立状态目录，BATCH_ID 取自 start 的实际响应。

```sh
"$DEV_CONTROLLER" --state-root "$STATE" start --output tui-final
"$DEV_CONTROLLER" --state-root "$STATE" reports "$BATCH_ID"
"$DEV_CONTROLLER" --state-root "$STATE" status "$BATCH_ID"
```

项目回归使用以下入口。

```sh
python3 -m unittest discover -s tests -v
python3 scripts/validate_m0_contract.py
git diff --check
```

本轮 195 项单元及集成测试通过，M0 校验返回 valid，Git 差异格式检查通过。故障注入测试使用临时真实文件和 SQLite，只替代 Codex 进程或其模型回答，以构造重复键、来源错配、复核不成立、畸形回答和响应期间源文件变化。分组边界使用已知输入大小控制。七个服务批次调用真实 CLI 和模型。

跨文件发现取决于 reviewer 能否先提出候选并列全必要引文。因容量分在不同派发组的文件不相互比较，status 提供实际分组。五对公开开发样例适合检查功能，尚不足以估计真实项目上的漏报率、误报率或建议一致率。未人为诱发真实服务吐出重复键，也未在个人正式安装的交互式 TUI 中验收显示。
