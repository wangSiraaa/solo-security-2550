# 两校学员号、同持示证与本地实操实验台

这是一个零第三方依赖的可运行模拟系统。它回答的问题是：

> 两所学校各自维护学号，姓名还可能相同，实验台怎样确认两张有效结业卡属于同一个此刻到场的人？

答案是：**不能靠姓名，也不能把两张卡直接拼在一起；必须另有“同一主体 + 本次到场 + 指定本台”的证明。**

系统实现了题目给出的两种合作方式，并默认演示隐私更强的 **学员持卡器模式**；登记处关联模式也完整实现并测试。

---

## 1. 运行

```bash
./run_demo.sh
```

或分别运行：

```bash
# 9 个单元/安全属性测试 + 14 个新台行程联锁测试（共 23 个）
python3 -m unittest discover -s tests -v

# 仓中指定的“已放弃样件误留待交”回归检查（修复后应打印 Control: ... 并退出 0）
python3 known_issues/released.py

# 完整剧情：持卡器模式 + 持卡器遗失补绑
python3 -m labbench demo --mode holder --dir runtime/holder-demo

# 完整剧情：登记处可更正关联模式
python3 -m labbench demo --mode registry --dir runtime/registry-demo

# 两种模式都跑
python3 -m labbench demo --mode both --dir runtime/demo

# 新台分段行程 / 转运凭据 / 独立值班联锁完整剧情（含两类阻断变异）
python3 -m labbench travel --dir runtime/travel
# 或一键核查：Git 参照检出 + 退席检查 + 全部测试 + 行程剧情
./run_travel_demo.sh

# 根目录便捷脚本
python3 demo.py
```

> 题目要求“用 Git 把发题提交单独检出作现场参照”。发题提交是浅克隆里唯一的
> `f9196b0 Initial task materials 2550`。已用 `git worktree add --detach
> reference_scene f9196b0` 把它单独检出到 `reference_scene/`（该目录已加入
> `.gitignore`）；可复现脚本是 `scripts/checkout_reference.sh`。在参照树里运行
> `PYTHONPATH=reference_scene python3 reference_scene/known_issues/released.py`
> 可复现修复前的 `ABANDONED_HANDOFF_PENDING` 失败；主工作区修复后同一检查通过。

演示全部通过时会打印：

```text
全部演示与内置断言通过。
```

各校有权看到的记录分别写到：

```text
runtime/demo/holder/exports/school_a_export.json
runtime/demo/holder/exports/school_b_export.json
runtime/demo/holder/exports/registry_only_export.json
```

公开回单在：

```text
runtime/demo/holder/public/receipts.jsonl
```

本地样件状态在：

```text
runtime/demo/holder/workspaces/bench_a/
runtime/demo/holder/workspaces/bench_b/
```

---

## 2. 我替你做的责任放置决定

| 事项 | 登记处关联模式 | 学员持卡器模式（默认选择） |
|---|---|---|
| 学号编排、发证、普通结业重办 | 各学校 | 各学校 |
| 换卡与换卡记录 | 学校保留旧卡/新卡记录；登记处保留**可更正关联及更正历史** | 学校保留换卡记录；新卡由原持卡器重绑。若旧持卡器遗失，则两校补卡后绑定到新持卡器 |
| 两校共同人员号 | 不需要交给学校；登记处内部保存两校账号连接 | **不存在共同人员号**；每校只得到一个互不相同的 `school_handle` |
| “两张卡属于同一人”证明 | 登记处针对指定实验台、nonce 出一次性证明，验证只返回 bool | 学员自己的持卡器检查两张卡都在本机绑定，针对指定实验台、nonce 出一次性证明 |
| 本次在场证明留在哪一方 | **实验台**：实验台保存本台 challenge/confirmation/席位记录；一次性票据验证后删除 | **实验台**：同左；持卡器只签署/生成当次票据，不形成学校可见的行程档案 |
| 旧台未结操作回单 | 旧台签发、指名新台、一次性交接；它只证明检查点，不证明新台到场 | 同左 |
| 公开回单 | 只含随机回单号、种类、结果；不含姓名、学号、卡号、台号、席位号、人员句柄 | 同左 |
| 持卡器彻底遗失且无备份 | 不适用，登记处仍可按身份核验后更正关联 | **登记处查不到也恢复不了跨校关联**；只能两校分别补卡，再用新持卡器重办绑定 |

关键边界：

1. **姓名从不参与授权判断。** `Bench._valid_cards()` 只检查卡状态、有效期、资格项和学校是否不同；没有 `name == name`。
2. **同校/异主卡不能生成同一主体证明。** 同名同学的 B 校真卡绑定在另一个持卡器上，持卡器拒绝把它和主角的 A 卡签入同一证明；伪造的证明编号在模拟验证器中只得到 `False`。
3. **证明绑定实验台和一次性 nonce。** A 台到场证明拿到 B 台或新 nonce 验证为 `False`；成功验证后票据立即删除，重放也是 `False`。
4. **旧台“未结操作回单”不是新台到场证明。** B 台接手必须另外取得 B 台 challenge 对应的本次同持/到场 bundle。
5. **学校导出最小化。** A 校导出不含 B 校学号/卡号、台号、席位、交接码；B 校导出同理。测试会扫描这些标记。
6. **公开回单不可串联行程。** 每条回单使用新的随机编号，不含人员、卡片、学校账号、实验台或席位标识。

> 这是题目允许的“模拟持卡器”：`ProofOracle.verify_bundle()` / `verify_one()` 对外只返回 `True` 或 `False`，用不可猜测的 proof ID 和验证后删除模拟一次性密码协议。它不是生产级密码学实现；真实系统应替换为受众绑定签名、随机 nonce、密钥保管和身份核验。

---

## 3. 完整剧情与题目要求的对应

`labbench/scenarios.py::run_core_scenario()` 自动执行并断言以下流程：

1. 学校 A 发学号 `A-1001` 的卡，学校 B 发学号 `B-2046` 的卡；两人姓名都叫“张伟”。
2. 学校 B 还给同名同学 `B-2099` 发了一张真实有效卡。
3. 主角的两张卡：
   - holder 模式绑定同一台 `HolderDevice`；或
   - registry 模式由登记处见证并保存关联。
4. A 台生成新 nonce；学员出具绑定 `bench_a + nonce` 的“同一主体 + 本次到场”证明。
5. A 台确认两卡当前有效、资格正确、证明成立后开席。
6. A 台对本地 JSON 样件执行 `inspect`、`measure` 两道工序。
7. 主动中断操作，生成指名 `bench_b` 的未结操作回单，剩余两道工序和检查点摘要随回单迁移。
8. 攻击：只把第二项换成 `B-2099` 的真卡。
   - 两张卡单独都有效；
   - 姓名相同；
   - 但同一主体证明不成立；
   - B 台拒绝开席，且不产生席位。
9. A 台到场证明改投 B 台：验证为 `False`；同一票据在 A 台正确 nonce 下原本成立，证明不是票据本身无效，而是受众/本次性不匹配。
10. 恢复主角原卡，在 B 台申请 handoff challenge：
    - 缺少 B 台本次到场依据时，旧回单也不能接手，且旧回单不被消费；
    - 补齐 B 台本次同持与到场证明后，B 台接受旧回单并继承检查点。
11. 同一旧回单再次重放被拒绝。
12. B 台 `resume` 后继续 `trim`、`verify`，工序索引从 2、3 连续完成，样件累计值为 `112`。
13. 正常退席；用同一席位凭证重复退席会返回同一个公开回单，不产生重复记录。
14. 重新取号、重新示证后可再次借台开席并退席。
15. 普通结业发证用同一幂等键重办，返回同一张卡。
16. 换卡后：
    - holder 模式由原持卡器重绑新卡；
    - registry 模式由当事人申请，登记处追加更正记录并把当前关联指向新卡。
17. 分别导出两校记录，并自动扫描跨校、跨台、席位令牌、交接码等隐私标记。

`run_holder_loss_demo()` 另外演示：

- 持卡器文件彻底删除且无备份后，无法解锁；
- 登记处的跨校关联查询返回 `None`；
- 两校分别核验本人并补卡；
- 学员用新持卡器绑定两张新卡后，才能重新开席、退席。

---

## 4. 代码结构

```text
labbench/
  store.py           # 随机 ID、摘要、带文件锁的 JSON 存储、JSONL
  identity.py         # School、HolderDevice、模拟 ProofOracle、Registry
  privacy.py          # 最小公开回单簿
  bench.py           # 实验台策略、开席/操作/中断/交席/接手/退席状态机
  transfer.py        # 实训侧：哈希链转运凭据簿 + 动作→区域定位 + 两侧对账
  travel.py          # 控制侧：9 格分段轨道/区域/车道/值班排班、ControlBoard、TravelController 行程联锁
  travel_scenario.py  # 新台交接压力剧情：短程 G3、等候整程 G8、两类阻断变异与内置断言
  lab.py             # 参与方装配、发证、换卡、学校导出
  scenarios.py       # 题目完整剧情、攻击用例、隐私审计、遗失演示
  cli.py             # python -m labbench ...（demo / export / travel）
tests/
  test_labbench.py   # 原 9 个身份/交接/隐私测试
  test_travel.py     # 14 个退席修复回归 + 转运凭据 + 行程联锁/变异测试
known_issues/
  released.py        # 仓中工件退席检查：已放弃样件不得误留待交（题目指定检查）
scripts/
  checkout_reference.sh  # 用 git worktree 单独检出诽题提交作现场参照
run_travel_demo.sh   # 参照检出 + 退席检查 + 全部测试 + 行程剧情一键核查
demo.py
run_demo.sh
```

### 常用 Python API

```python
from pathlib import Path
from labbench.lab import Lab
from labbench.scenarios import run_core_scenario

# 直接跑带断言的完整场景
run_core_scenario(Path("runtime/demo/holder"), mode="holder", log=print)

# 或手工装配
lab = Lab.create("runtime/manual", mode="holder", reset=True)
cast = lab.seed_named_cast()

nonce = lab.bench_a.create_challenge("open")
bundle = cast["protagonist"].issue_bundle(
    [cast["a_card"]["card_id"], cast["b_card"]["card_id"]],
    bench_id="bench_a",
    nonce=nonce,
    oracle=lab.oracle,
)
seat, token = lab.bench_a.open_seat(
    bundle,
    resolve_card=lab.resolve_card,
    verify_identity=lab.verify_identity,
    receipt_book=lab.receipt_book,
)
lab.bench_a.start_operation(token)
lab.bench_a.operate_next(token)
lab.bench_a.interrupt_operation(token)
handoff_code, receipt = lab.bench_a.create_handoff_receipt(token, "bench_b")
```

---

## 5. 新台分段行程、转运凭据与独立值班联锁（交接压力扩展）

题面后半段的问题是：**旧台有人撤回样件、学员正式放弃后，实验区的模拟新台分段行程还能开到哪一格？** 这部分是零第三方依赖的可运行模拟，入口 `python3 -m labbench travel`，剧情与断言在 `labbench/travel_scenario.py`，测试在 `tests/test_travel.py`。

### 5.1 先修的仓中缺陷：已放弃样件误留待交

`known_issues/released.py` 复现的缺陷是：旧台中断并开出指名 `bench_b` 的未结交席回单后，学员走 `exit_seat(..., abandon_interrupted=True)` 正式放弃，席位和工序都正确关闭为 `closed/abandoned`，但那张交席回单仍停在 `unsettled`——已放弃样件被误判为“仍需接席、继续待交”。

修复在 `Bench.exit_seat`（`labbench/bench.py`）：放弃分支在同一事务里把本席所有仍 `unsettled` 的交席回单结清为 `abandoned`（记录 `closed_reason=student_formally_abandoned` 与 `workpiece_disposition=left_on_bench_awaiting_pickup`），并在席位事件里记录结清的回单 ID。结清后的回单被 `consume_handoff_receipt()` 拒绝（它只接受 `unsettled`），重复退席仍幂等返回同一终了回单。**早先的同人核身、受众绑定、一次性 nonce、终了回单逻辑全部未改，原 9 个测试照旧通过。**

### 5.2 现场布局与“能开到哪一格”的答案

轨道是 9 个离散格 `G0…G8`，分三个轨段/区域，另有一个轨外封存区：

| 格/段 | 区域 | 含义 |
|---|---|---|
| `G0–G3`，段 `seg_short_isolated`，终点 **G3（第 3 格）** | `AREA_SHORT_BAY` / `ZONE_ISOLATED` | 与旧区**物理隔离**的短程；G3 与 G4 之间有物理隔离隔断 `BARRIER_ISO`（默认 `present_locked`） |
| `G4–G6`，段 `seg_shared_old`（整程的一部分），锚点 **G5** | `AREA_OLD_DOCK` / `ZONE_OLD_SHARED` | 旧实训台交接/取件停靠区，即被放弃样件留台待取的位置 |
| `G7–G8`，整程 `seg_full_route` 终点 **G8（第 8 格）** | `AREA_FAR_BAY` / `ZONE_FAR` | 新台远程段 |
| 无格 | `AREA_ARCHIVE` | 完成封样样件的轨外封存区 |

同一次交接压力下（放弃件 `WP-OLD-ABANDON-01` 占用 G5、共享区被安全班禁用、隔断保持锁定），安全班选择**先行短程**：持 `travel.enable_temporary` 的安全值班长启用 `seg_short_isolated`（启用前 `_isolation_report()` 核验格集与旧区不重叠、边界隔断在位锁定），持 `travel.execute_approved` 的当班操作员逐格执行，模拟臂真实经过 `G0→G1→G2→G3` 并在 G3 完成。

另一条允许路径是**等候拆除占位后执行整程**：取件动作落转运凭据后，控制侧把 G5 复核为 `known_empty`；期间 G6 传感器无回报（`unknown`），整程申请被 fail-closed 拒绝；复勘 G6 为空、共享区重新启用、隔断按整程打开、持 `travel.authorize_full` 的值班长批准后，臂逐格走完 `G0→…→G8`。

> 直接答案：**压力当下新台最多开到第 3 格（G3，隔离短程终点）；把 G5 占位件取走并完成边界复核后，整程可以开到第 8 格（G8）。**

### 5.3 实训侧：可持续核查的转运凭据与区域定位

`labbench/transfer.py` 的 `TransferLedger` 是仅追加 JSONL（`runtime/travel/training/transfer_credentials.jsonl`），每条凭据含 `credential_id`、序号、动作种类、工件号、`occupied_area`（区域/分区/轨格/锚点/占用状态）、来源引用（席位、工序、交席回单、终了回单、检查点摘要）、`prev_digest` 与自身 `digest` 哈希链。`ledger.verify()` 可随时重算，篡改任意一条都会使摘要或链校验失败（有测试覆盖）。剧情中真实产生 5 条：

1. `handoff_takeover_pending` —— 旧台中断已签交席，仍需接席，定位 G5；
2. `exercise_abandoned_awaiting_pickup` —— 正式放弃、交席结清、工件留 G5 待取；
3. `exercise_completed` —— B 台同人核身后完成四工序、终了回单幂等，定位轨外 `AREA_ARCHIVE`；
4. `workpiece_picked_up` —— 取走占位件、解除 G5 占用；
5. `workpiece_placed_in_shared` —— 合法完成件重新进入共享区 G5（变异一）。

实训台账是证据；控制侧**不读台账做运动决策**，而是在自己的控制板里独立维护车道状态，并通过 `reconcile_ledger_with_board()` 与台账对账。

### 5.4 控制侧：独立三核对与“真止动/真执行”

`labbench/travel.py` 的 `ControlBoard`（每场景一个目录，`control_board.json` 事务存储 + `control_events.jsonl` 事件流）独立持有：

* **区域禁用**：`areas[*].state = enabled/disabled`，由值班长 `set_area_state()` 切换，带原因/操作人/时间；
* **在岗授权**：`posts / persons / assignments` 排班，授权按“岗位当前当班人 → 本人权限项 + 在班”核对，**姓名不参与**；权限项包括 `travel.enable_temporary`（启用临时行程）、`travel.authorize_full`（整程）、`travel.execute_approved`（执行获准段）、`area.control`；
* **当前臂位置**：`arm.position_cell` 与逐次 `history` 移动记录，每一格步进都在文件事务里真实更新。

`TravelController.enable_segment()` 在开放轨段前做值班核对 + 全段预检（每个格的区域状态、车道状态、跨边界隔断状态、短程物理隔离证据）；`start_trial()` 再核操作岗授权与臂起点；`step()` 每进一格重新核对授权和目标格联锁。任一不通过：

* 开放前失败 → 不创建轨段，写 `denials` 与 `stop_records`（`phase=enable_preflight/enable_authorization`，位置 G0），抛 `MotionInterlock` 或 `AuthorizationDenied`；
* 运行中失败 → 臂在**当前安全格**置 `stopped`，轨段置 `stopped`，写含原因码与 blockers 的止动记录和 `arm_stopped_by_interlock` 事件，再抛 `MotionInterlock`——移动语句根本不执行，不是只写一条告警。

车道状态词只有 `known_empty / occupied / unknown`：`unknown`、记录缺失、甚至布局里不存在的车道（如 `G9`）一律按未知阻断（`lane_state_unknown`）。`ControlBoard.opened_segments()` / `stopped_positions()` / `audit_view()` 以及 `control/control_audit.json` 可查所有开放过的轨段、到达过的最远格、已停位置、原因码、拒绝记录和事件流。

### 5.5 同一次交接压力下的两个阻断变异（均有断言）

* **变异一：合法工件重新进入共享区。** 整程在清空复核后已开放，臂真实走到 G4；凭第 3 条 `completed` 凭据的合法封样件被重新放入 G5（实训落 `workpiece_placed_in_shared`，控制侧独立收到占用回报）。下一次步进被 `lane_occupied` 联锁在 **G4 真正止动**，G5–G8 从未到达，轨段 `stopped@G4`、止动记录可查。合法性不影响占用判断。
* **变异二：负责岗位换成无权启用临时行程的人。** 把 `post_safety_lead` 的当班人从持权安全值班长换成只有 `record.read` 的值班文员，再申请启用短程 → `duty_not_authorized` 授权拒绝，轨段不开放、臂保持 G0，拒绝与 G0 拦截记录可查；把岗位换回合格值班长后，同一控制板上短程立即恢复并走到 G3（对照）。

对应自动化测试见 `tests/test_travel.py`（14 项），包括指定检查脚本子进程回归、放弃结清、哈希链防篡改、未知/缺失/布局外车道、区域禁用、隔断状态、运行中占用止动、两类换岗/越权、在班状态与 CLI 入口。

常用 API：

```python
from pathlib import Path
from labbench.travel_scenario import run_travel_scenario

result = run_travel_scenario(Path("runtime/travel"), mode="holder", log=print)
print(result["answer"]["pressure_scene"]["max_permitted_cell"])  # G3
```

---

## 6. 安全边界与后续生产化

当前存储中的 `*_secret`、席位能力串和交接码是本地模拟能力凭证；运行目录权限设为 `0600`，但不应把 `runtime/` 公开或提交。

若要变成真实系统，应替换：

- 模拟 proof ID → 持卡器私钥对 `bench_id`、nonce、卡集合、本次到场时间的签名；
- 本地 JSON 学校记录 → 学校签发的可验证数字证书/凭证；
- 不可猜测交接码 → 旧台签名的检查点收据和双方认证通道；
- 本地到场确认 → 实验台现场读卡器/短时效动态二维码/近场证明；
- 明文运行目录 → 操作系统密钥库或加密存储；
- 模拟车道回报/值班排班/臂位置 → 带安全认证的轨道传感器、硬接线安全继电器/PLC 联锁、
  电子作业票与岗位资质系统；本模拟的“每格步进前重核、失败即在当前格止动并留可查记录”
  应对应真实的安全联锁回路，而不是仅软件告警。

即便生产化，本模拟中确定的边界仍应保留：**姓名不判同、证明受众绑定、到场依据每台重取、公开回单不可关联、学校导出按最小权限分离；行程侧则保留“放弃即结清未结交席、未知车道一律按未知阻断、授权按岗位权限而非姓名、占用/区域/授权/位置四项独立核对且不通过即真止动、开放轨段与停止位置全程可查”。**
