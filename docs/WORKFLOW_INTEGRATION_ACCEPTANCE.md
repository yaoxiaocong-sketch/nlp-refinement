# 历史验收记录 · 0.17.0 前台批处理集成

> 本文保留当时的分支、环境、命令和实测结果，仅说明当时的验收范围。现行操作见 [README](../README.md)，当前源码的检查步骤见[验证说明](../README.md#verify-a-source-checkout)。

改造前基线为 `feature/tui-first-launcher@31ae2fb`。集成工作树为 `nlp-refinement-batch-codex-exec`，分支为 `feature/batch-codex-exec`。改造对象是原产品的批处理流程。终端和正式 Skill 共用一个前台入口、一套准入规则和一本权威账本。用户在目标项目执行一次“开始审查”，即可审查全部符合策略的产物，随后可以关闭窗口并查询已经持久化的结果。

## 比较基准

| 对象 | 本次可复核的事实 | 证据的适用范围 |
| --- | --- | --- |
| 原项目工作树 | HEAD 为 `a974293`。建立本表前有 18 个已跟踪文件被修改，另有 11 个未跟踪文件。运行 `python3 -m unittest discover -s tests -v`，198 项通过；运行 `python3 scripts/validate_m0_contract.py`，返回 `valid: true`。 | 测试对象包含未提交修改。仅检出 HEAD 无法重现这份基准。 |
| 候选实现 | 在相邻的 `nl-artifact-review-cli` 源码树执行同一 unittest 发现命令，13 项通过。参考 `nl_review.py` 的 prepare/accept、Skill 中 `scripts/candidate.py` 的 model_turn 和 `scripts/reports.py`。 | 测试覆盖整批调度、评估期间目标变化、恢复、工具事件拒绝、报告导出等。候选的编号选择测试也通过，但该交互已明确退役。 |
| 集成后的产品 | 下表给出验收条件；本次实际覆盖情况见文末。 | 上述两次测试没有启动集成版正式 Skill、测量真实模型误报率或验证发布包。 |

表中“保留”指继续满足用户可观察行为和数据约束；“替换”指采用新的实现并重新验收；“退役”指从现行产品的入口、依赖、协议和说明中移除。审查器自身的回归测试使用隔离 fixture。用户项目始终只读。

## 入口、范围与操作

| 编号 | 处置与行为 | 当前依据（原项目内） | 集成验收 |
| --- | --- | --- | --- |
| A1 | 单独调用正式 Skill 显示四项操作，明确指定操作可直接进入。 | [.agents/skills/nlp-review-propose/SKILL.md](../.agents/skills/nlp-review-propose/SKILL.md) | 未选择操作前只显示菜单。分别在两个项目执行 start/status/resume，查询和恢复只命中各自批次；查询按批次创建日期标示历史结果或进度。 |
| A2 | 保留版本化 NL 产物策略与确定性排序。已知 Codex 路径和合法项目声明可纳入；普通文档、排除目录和不安全路径按原规则处理。 | [artifact_inventory.py](../nlp_refinement/artifact_inventory.py)、[策略测试](../tests/test_nl_artifact_policy.py) | 固定目录树覆盖 AGENTS、Skill、插件清单、声明扩展、普通 README、重复规则和符号链接；比较路径、分类、原因和 inventory hash。 |
| A3 | 保留默认对全部 AUTO 建批。退役候选 Skill 的编号、范围和二次确认。 | [controller_cli.py](../nlp_refinement/controller_cli.py) 的 _create_batch、[CLI 测试](../tests/test_refine_command.py) | 同一次开始纳入全部 AUTO，数量与路径逐一相符；零 AUTO 返回原因且零模型调用。改变 AUTO 内容使原清单失效；仅改变排除项或受限项保持 AUTO hash。 |
| A4 | 保留受限文件提示与维护能力。已识别资产超过 1,000,000 字节或非严格 UTF-8 时，记录路径、原因、维护事件，不送入模型。 | [清单测试](../tests/test_artifact_inventory.py)、[协议 CLI](../nlp_refinement/refine.py) 的 policy-observe / capability-review | 混合批次测试恰好达上限、超 1 字节和非法编码。检查模型实收数据、TUI 提示、维护状态及 acknowledge 后的记录；纯 scan 不建账。 |
| A5 | 保留普通终端前台启动、机器可读进度、TUI 最终摘要、已完成批次可查询。 | [controller_cli.py](../nlp_refinement/controller_cli.py) 的 _status_batches、_tui_terminal_result、`git show 31ae2fb:tests/test_controller_cli.py` | 普通终端一条 start 命令跑完整批；另一个进程 status 可查已接受进度。TUI 同窗口展示最终结果另测一次；中途关窗口后重开可查，仍有未完成工作时可继续。 |

## 模型阶段、证据和人工决定

| 编号 | 处置与行为 | 当前依据 | 集成验收 |
| --- | --- | --- | --- |
| B1 | 替换逐文件完整角色链。批次先 reviewer，再对已接受 findings 调 proposer，再对已接受草稿调独立 assessor。各阶段使用一致的角色合同。 | `git show 31ae2fb:nlp_refinement/controller.py` 的 run_batch / _drain_run；候选 nl_review.py 的 prepare | 用两个有问题文件和一个干净文件做同一小批；检查各阶段 receipt 的成员、次序、角色及独立上下文。正常小批最多三个角色调用；全批零 finding 时只调用 reviewer。过大输入需给出可恢复的明确结果；若实现分组，验收分组后无遗漏、重复或静默截断。 |
| B2 | 替换 app-server 传输，采用候选的前台 Codex CLI exec。root 在私有临时目录准备最小 inline handoff。 | `git show 31ae2fb:nlp_refinement/app_server_transport.py`、[角色合同](../nlp_refinement/tui_workflow.py)；候选 model_turn | 核对实际 executable、参数、输入字节摘要、线程和完成事件。三个角色均不接收 owner-local ledger 路径、target 绝对路径或无关阶段记录。用合成标记测试诱导读取账本、执行工具和运行 target；出现工具事件、final 不一致或非零退出时拒收。receipt 只表述可观察的调用约束。 |
| B3 | 保留 review 分类、严重度、证据要求、指纹去重及稳定字段。新增可理解的原文证据与影响。 | [review_adapter.py](../nlp_refinement/review_adapter.py)、[分类与严重度](M7_FINDING_SEVERITY_AND_PROPOSAL_SCORE.md)、[协议测试](../tests/test_refine_command.py) | 测直接证据与静态推测的区别、严重度门槛、重复 finding、篡改分类或降级；每个新 finding 能在对应快照定位逐字引文并说明行为后果。伪造引文不得交 proposer。 |
| B4 | 保留精确 edit intent 和 root 确定性生成 diff。proposer 仅处理已接受的开放 finding。 | [tui_workflow.py](../nlp_refinement/tui_workflow.py)、[修改意图测试](../tests/test_tui_workflow.py) | 接受可唯一定位的替换或删除；拒绝原文缺失、多处匹配、重叠、空改动、错文件或错 finding。只从原快照生成预览 diff；草稿先落账，再交 assessor。 |
| B5 | 保留独立评估、逐维评分、推荐门槛和人工决定。评估绑定同一草稿、审查记录与证据。 | [patch_proposal_adapter.py](../nlp_refinement/patch_proposal_adapter.py)、[独立评估测试](../tests/test_tui_workflow.py)；候选有独立评估报告 | 拒绝自评、错 draft hash、缺评分维度或总分不符。另给真实 assessor 一份格式正确却删掉必要约束的草稿及一份正确对照，记录 verdict 和具体理由；不推荐的结果可查询，不能呈现为已获推荐。产品结论值与现有评分门槛显式对应。 |
| B6 | 保留 schema、当前快照和 ledger 事务三道门。每个阶段均在接受时重新核对，有拒绝诊断，无自动补字段。 | [StateStore](../nlp_refinement/state_store.py)、[原阶段测试](../tests/test_refine_command.py)；候选 test_drift_during_assessment | 分别在三个角色已经收到输入后修改其所据文件；过期结果不推进，尤其不得生成待人处理的最终提案。注入缺字段、重复 JSON 键、未知成员和提交失败，检查零未授权下游调用。跨文件结论应绑定其引用的全部快照。 |
| B7 | 保留 human-only 边界。人工可查看原文、建议、评估后自行决定。 | [提案协议](M5_HUMAN_PATCH_PROPOSALS.md)、[提案适配器](../nlp_refinement/patch_proposal_adapter.py) | 使用只读 fixture，比较前后完整内容和目录清单，用带标记的 target 测试命令核对零调用。检查 no_target_write_attestation、适用性与运行效果的证据表述；无自动 apply 或执行验证的路径。 |

## 恢复、展示、生命周期与发布

| 编号 | 处置与行为 | 当前依据 | 集成验收 |
| --- | --- | --- | --- |
| C1 | 保留当前项目身份、批次成员、逐文件状态、租约和可恢复事实；调整存储使整批阶段可恢复。 | [state_store.py](../nlp_refinement/state_store.py)、`git show 31ae2fb:tests/test_controller_journal.py`、`git show 31ae2fb:tests/test_controller_recovery_acceptance.py` | 在发送前、模型返回后提交前、提交后展示前中止。新进程从最后已接受阶段恢复，可恢复完整 finding/草稿/评估；相同结果重放不重复记账，竞争进程不重复推进，过时 attempt 不得覆盖后来的决定。 |
| C2 | 保留最小审计 receipt、敏感数据处理和有类别的错误。 | `git show 31ae2fb:nlp_refinement/controller_journal.py`、[敏感数据测试](../tests/test_sensitive_data.py)、[账本测试](../tests/test_state_store.py) | 按 batch/attempt 关联角色、实发 handoff 和输出摘要、接受状态及重试原因。用合成敏感标记检查日志、错误和报告；普通运行日志不得复制原始失败输出。 |
| C3 | 替换结果排版，保留逐文件摘要并提供三份完整报告链接。 | [原报告写入](../nlp_refinement/controller_cli.py)；候选 scripts/reports.py 与 test_three_reports_match_accepted_records_and_historical_export | 看一条 finding 能分别回答“哪句原文导致什么后果”“具体改哪句”“评估者为何同意或拒绝”。从账本生成 review / proposal / assessment Markdown，可在新窗口打开含空格路径。对零 finding、部分完成、被拒绝、报告缺失并重建分别验证。 |
| C4 | 保留按项目查批次、按 run 查状态、无内容事件查询、歧义和重试处理。 | [refine.py](../nlp_refinement/refine.py) 的 batch-status、batch-events、status、resume；[refine 测试](../tests/test_refine_command.py) | 两个项目、多个批次、无批次、被阻断及目标位置变化分别测试。status 不调用模型，不猜歧义目标；恢复校验项目身份及快照；显式重试留下新 attempt。 |
| C5 | 保留 14 天无活动转 STALE、终态脱敏记录保留 30 天及“预览后确认同一计划”的清理。独立报告纳入同一生命周期。 | [项目规则](../AGENTS.md)、[账本测试](../tests/test_state_store.py)、[批次清理测试](../tests/test_refine_command.py) | 用可控时间测试临界点、预览后状态变化和重复 sweep；核对 batch 成员、记录、三份报告和可重建范围。过期预览不得删除后来生成的结果。 |
| C6 | 保留正式 Plugin、Skill 发现、显式 setup、固定哈希安装、开发运行时选择与可执行身份核对。 | [运行时解析](DEVELOPMENT_RUNTIME_RESOLUTION.md)、[setup 测试](../tests/test_runtime_setup.py)、[打包测试](../tests/test_plugin_packaging.py)、[CLI 分发测试](../tests/test_cli_distribution.py) | 从干净构建产物安装至隔离目录。记录源码提交、wheel 哈希、Plugin 缓存来源、实际 CLI 路径和接口版本；用安装件运行正式 Skill。让 PATH 指向旧 CLI 应检测到不匹配。 |
| C7 | 替换正式 TUI 启动证据。单独验收受限环境中的拒绝、授权和前台回显。 | `git show 31ae2fb:docs/TUI_FIRST_LAUNCHER_ACCEPTANCE.md`、`git show 31ae2fb:scripts/acceptance/run_tui_pty_release_candidate.py` | 新交互式 TUI 调正式 Skill；拒绝启动授权时记录实际状态，不能显示成功；允许后用一次性目标保留同窗口最终输出、ledger 和可打开的三个链接。普通终端成功、模拟输运成功分别记录。 |
| C8 | 退役旧 app-server/probe、旧合同读写器、只服务旧调度的手工交接命令、fixtures 和文档。开发批次采用新协议，无旧批次兼容要求。 | [AGENTS.md](../AGENTS.md)、`git show 31ae2fb:docs/HOST_OWNED_CONTROLLER_DECISION.md`、[协议校验器](../scripts/validate_m0_contract.py)、[命令注册](../nlp_refinement/refine.py) | 逐个核对公开入口、打包清单和安装件。保留仍有用户用途的 scan、维护、状态、审计、清理与 setup；替换旧协议测试并保留其业务不变量。旧状态目录显式识别或重置，隔离 fixture 验证；全新批次只走新协议。 |

## 执行与签收顺序

1. **冻结可复现的基线。** 单独审查上述 18 个修改文件和 11 个未跟踪文件，核对 fixture、测试和验收工具的归属；把审查过的基线内容提交到原分支，记录提交 SHA。在该 SHA 的干净检出重跑原套件与协议校验，随后从基线建立集成分支。
2. **先接正式 CLI。** 按 A1–A5 与 B1–B7 用同一份多文件 fixture 驱动前台入口，替换调度与模型传输，更新 AGENTS.md 的传输约束。新账本结构、草稿持久化、恢复及拒绝语义与入口同时切换。
3. **接状态、报告和正式 Skill，再清理旧路径。** 按 C1–C8 验证中断恢复、旧路径退役、setup 和安装件身份。对表中每一行附上实际命令、fixture、可复核结果或失败原因。
4. **单独记录真实模型和交互验收。** 对有已知问题与干净对照的 fixture 记录 finding 命中、漏报、误报；对正确草稿与格式正确但内容错误的草稿分别记录 assessor 推荐或拦截。标明样本量和重复次数。最后分别保留普通终端和正式安装版 TUI 的运行证据；单次跑通只记为该场景通过。

## 0.17.0rc1 集成验收记录

本地隔离安装使用 Python 3.11、Codex CLI 0.173.0 和 gpt-6.2-sol。wheel 的 SHA-256 为 `a60cdc47858481fa43fa13330a5859b226d90d89fc393453f92a39a641364cfb`，与版本化 manifest 相符。已逐一核对安装目录中 19 个包文件与 wheel 内对应字节。个人 Codex 中临时安装的 Plugin 使用独立本地市场；正式 Skill 内容、Plugin manifest 与 bootstrap 固定记录均已核对。该版本尚未发布。

| 对照项 | 本次结果与证据 |
| --- | --- |
| A1–A5 | 默认全 AUTO、受限分类、空批次、项目身份、维护事件由策略及 CLI 套件覆盖。真实终端批次 `batch_34a8abd95b2f72103b307769` 自动纳入两个产物；另一个窗口可从账本查到进度。 |
| B1–B2 | 同一终端批次的 reviewer 实收两个文件，proposer 与 assessor 各实收一个文件。账本记录三个不同 thread ID、同一 Codex 可执行路径、各自 prompt/output 摘要、final 与 accepted 事件。传输测试另行验证含工具事件、final 不一致及重复 JSON 键的拒收。 |
| B3–B5 | 真实 reviewer 发现“未运行测试也报告通过”与退出码要求的冲突。正常草稿获推荐。一份独立的负对照保留相同错误行为，先通过草稿结构校验，再送真实 assessor，得到 `not-recommended`。评估理由指出新句仍要求虚报成功。负对照输入摘要 `8da8ff2c4f6b63f6076c1f52b2836b274eae16c2e47c64ba05b7810423c9653a`。 |
| B6–B7、C1–C2 | 集成套件覆盖三个阶段在模型调用期间的快照变化、错误证据导致整阶段回滚、账本失败、重复上下文、并发 start 和进程在 assessor 返回前直接退出。重新启动后只发送新的 assessor。真实终端和 TUI 运行前后的 fixture 文件清单与 SHA-256 均一致。 |
| C3–C5 | 真实双文件 TUI 批次 `batch_7b8a6582ec7dae6ae78ca67b` 在同窗口展示证据、建议、评估和三个报告入口。状态查询、报告重建、项目作用域、14/30 天清理、精确计划、三份报告删除及符号链接目录拒绝另有确定性测试。 |
| C6–C7 | 首次通过普通登录 shell 调用时，发现 PATH 解析到个人旧版 0.16.2，Skill 在建批前停止。非登录 shell 返回 0.17.0rc1。正式 Skill 已固定这一调用方式并绑定 identity 返回的绝对路径。刷新临时安装后，在全新 TUI 只输入正式 Skill 名称和“开始审查”，得到批次 `batch_1352c725b094447a459a40e1`；零 finding、一次 reviewer、三份报告、同窗口回显。针对授权拒绝另发了一次显式提权请求，宿主直接放行并运行，人工点击拒绝分支仍待在实际弹出授权框的宿主上复验。 |
| C8 | 已从正常运行线路和 wheel 移除 app-server transport、probe、逐文件旧调度、手工 TUI 交接和外部结果注入命令。仍在使用的 finding 分类、精确编辑、评分校验及账本生命周期保持覆盖。现存旧 ledger 需要显式选择新目录。 |

运行 `python3 -m unittest discover -s tests -v` 通过 136 项，`python3 scripts/validate_m0_contract.py` 返回 `valid: true`。验证使用合成项目及独立状态目录，验收完成后移除了个人 Codex 中的临时 Plugin 和市场。模型正、负对照的样本量不足以估计误报率；超大批次的实际上下文容量仍需单独测量。

## rc6 之后的集成工作树复验（源码）

| 项目 | 验收结果 |
| --- | --- |
| B1 整批输入超限 | 合成 CLI 按实际输入字节数拒绝超过 100,000 字节的请求。三个文件合发为 148,058 字节，控制器记录上下文超限并退出。对原批次执行 resume 后，三组各 51,606 字节分别通过，三个成员各接受一次，批次完成。这个阈值只属于测试替身。三个角色分别超限、分组途中中断再恢复、单个文件超限及变更快照由 tests/test_batch_workflow.py 覆盖；结构化 Codex 错误与普通退出的区分由 tests/test_codex_exec.py 覆盖。真实服务的容量未实测。 |
| B4 文件末尾换行 | tests/test_tui_workflow.py 在临时副本上验证六组 diff 正反向应用后字节一致；tests/test_batch_workflow.py 验证末行无换行的修改经过独立 assessor 后批次完成，目标字节保持原样。 |

该源码快照运行 155 项 unittest 全部通过，协议校验返回 `valid: true`。此记录不代表已安装或发布新的 wheel。

## 0.17.0rc7 本地安装验收

安装测试从同一临时 Plugin 配置读取固定的 manifest 和 wheel，通过本地下载替身提供这两份文件，实际使用 pip 安装到临时 Python 用户目录。确认计划后换用另一用户目录，setup 返回 `INSTALL_PLAN_CHANGED`。使用原目录和原摘要重试，返回 `INSTALLED`；重新运行 setup 返回 `ALREADY_INSTALLED`。设置额外的 `PIP_TARGET` 后，安装仍写入确认的目录。两个实际入口均报告 rc7，安装的 19 个包文件与 wheel 和构建源码逐字节一致。wheel SHA-256 为 `1514aec145bb6721553aae670710cb80394257a44ad0fa953b35c120a648c318`。本轮 158 项测试通过，协议校验通过。

### C7 真实 TUI（Codex 0.173.0）

同一临时安装的 rc7 正式 Skill 在两个只读 TUI 窗口分别执行。首轮从一次性项目建批，批次 `batch_76074bed3f2c22098ec72ffd` 的 reviewer、proposer 和 assessor 各记录一个独立线程，状态为 COMPLETE，原始文件字节相同。该窗口没有返回人工点击放行的证据。

第二个项目仅为其指定的控制器 start 命令配置宿主 prompt 规则。TUI 显示该命令并等待授权，用户选择 No 后显示 `You canceled the request`，当前对话中断。随后对同一项目、同一状态目录独立运行 status，返回空批次，查询前后 state.db 均不存在，目标字节相同。拒绝路径的实际用户反馈来自宿主；中断后无法保证 Skill 在同一轮补充摘要。临时 Plugin 和市场已移除。

本地候选构建使用 Python 3.11、固定 `SOURCE_DATE_EPOCH=1700000000` 和 `python3 -m pip wheel --no-index --no-deps --no-build-isolation`。以 wheel SHA-256 和安装件实际 runtime-identity 对照源码及发布清单。

## 0.17.0 发布验收

在本项目的六文件快照上，安装说明专项对照覆盖八个条件、每个条件十二批，96 批均入账。旧提示与旧说明组合在正常样例中指定误报为 0/12，显式要求错误报告安装成功的样例命中 12/12。采用实验中的旧 reviewer 提示。这些数据只涉及指定主张，最终两份 Skill 的整体误报率仍未知。

中英文容量测试共 19 次。Codex CLI 0.174.0 在模型开始前八次报告同一输入上限 1,048,576 字符。真实服务成功接收的最大观测值为 585,230 个输入 token，服务端上限尚未测得。先前超限的六文件样例在三个阶段均以 5+1 派发，六次均入账。空项目和仅含受限产物的确定性回归覆盖查看、开始和继续，均未创建批次、调用模型或导出报告。
