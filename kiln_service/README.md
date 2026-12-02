# 陶艺协会 · 拼炉判级与巡展预订模拟服务

纯 Python 标准库实现（无第三方依赖），包含三套相互独立、可同端口共存的模拟业务：

1. **拼炉与样片判级**（原有）：拼炉排程、预估/实际分级、有号订正、外借冻结与追查；
2. **巡展预订**（原有，`kiln_svc/tour_*`）：馆方预订受理闸门、只向前模拟时钟与模拟库存、
   跨馆调拨接续、字典序全局重排、取件时刻整套原子交接、逐件外借凭证与订正追查、
   逐件归还与逾期断供，以及并发串行化的可解释处理顺序；
3. **模拟保证金结算**（新增，`kiln_svc/deposit.py` + `kiln_svc/tour_store.py`）：
   每件器物配置整数押金额与每超时单位迟还费、出资方（展馆/赞助方）本地模拟账户初始余额；
   交接前按 `(预订, 出资方)` 设置授权上限/撤销（最后一次有效为准，授权不占余额）；
   交接时按展位 ID、出资方 ID 顺序整套原子分担占款，任一件凑不齐则整套不交接/不发证/不占款；
   交接后固定每张凭证的押金、费率与出资明细；归还后按凭证登记损伤（最后一次有效）；
   财务逐凭证按“实际超时迟还费 + 损伤”应赔、最多扣足押金、按原出资顺序扣款并退回余款，
   应赔/实扣/逐方明细分别列明；请求号幂等、同号改内容拒绝；数据目录原子快照持久化，
   重启恢复与交接/结算中断的“整笔生效或尚未生效”。

所有数据均为模拟数据，金额为非负整数模拟单位，**不接任何真实支付**。两套库存与外借入口分离：巡展器物的外借只走交接入口
`POST /api/tour/bookings/{id}/handover`，拼炉件仍走原有 `POST /api/loans`。
保证金是巡展服务的可选能力：不传 `--deposit-config`/`--data-dir` 时与旧版用法完全一致。

## 目录结构

```
kiln_service/
├── kiln_svc/
│   ├── models.py        # 领域模型（炉次、件、摆位、分级边界、排程结果）
│   ├── geometry.py      # 形状旋转、摆位生成、重叠/四邻接/釉料禁配判定
│   ├── grading.py       # 预估分级与实际分级
│   ├── scheduler.py     # 排程优化（回溯枚举 + 剪枝）与未入选解释
│   ├── service.py       # 应用服务（锁、确认、见证、订正、外借、追查、ApiError）
│   ├── http_app.py      # 拼炉标准库 ThreadingHTTPServer JSON 接口
│   ├── mock_data.py     # 手工设计的模拟炉次 K1（6x6）
│   ├── tour_models.py   # 巡展领域模型（预订/展位/器物/方案/凭证/追查/事件）
│   ├── tour_data.py    # 巡展模拟世界 T1（3 馆、调拨矩阵、14 件器物）
│   ├── tour_scheduler.py# 巡展配器优化器（时间链回溯 + 字典序目标 + 朴素暴力校验器）
│   ├── tour_service.py  # 巡展应用服务（时钟、受理闸门、重排、交接、归还、追查、
│   │                    #   请求号幂等、快照持久化、保证金编排）
│   ├── deposit.py       # 保证金配置/模拟账户/授权/分担规划/验收/结算/回执与编解码
│   ├── tour_store.py    # 本地数据目录原子 JSON 快照 + 请求号流水 + 内容指纹
│   └── tour_http.py     # 巡展 HTTP 接口与“拼炉+巡展+保证金”同端口综合服务
├── tests/               # 120 个 unittest（含朴素枚举校验、并发、HTTP 集成、
│                        #   保证金分担/结算/幂等/持久化/子进程崩溃恢复）
│   ├── _deposit_crash_driver.py  # 崩溃恢复子进程驱动（不被 test_*.py 发现）
│   └── test_tour_deposit.py     # 保证金 36 个测试
├── deposit_demo.json    # 可复现保证金演示配置（14 件器物押金/费率 + 2 个出资方账户）
├── run_server.py        # 拼炉 HTTP 服务入口
├── run_tour_server.py  # 巡展 HTTP 服务入口（默认 8090；支持 --data-dir/--deposit-config）
├── run_all_server.py    # 同端口综合服务入口（拼炉 + 巡展 + 保证金，默认 8080）
├── run_tests.py         # 测试入口
├── demo_inprocess.py    # 拼炉进程内全流程演示
├── demo_http.sh         # 拼炉 curl 全流程演示（自动起停服务）
├── demo_tour.py         # 巡展进程内全流程剧情演示
├── demo_tour_http.sh    # 巡展 curl 全流程演示（带状态码断言，自动起停服务）
└── demo_deposit_http.sh # 保证金 curl 全流程演示（分担/结算/幂等/重启恢复断言）
```

## 快速开始

```bash
# 测试（可复现，无随机性依赖；ID 中含随机串的只有外借/追查/验收/结算单号）
python3 -I run_tests.py -v

# 进程内演示（拼炉 / 巡展）
python3 -I demo_inprocess.py
python3 -I demo_tour.py

# 拼炉 HTTP 服务（原有）
python3 -I run_server.py --host 127.0.0.1 --port 8080
# 巡展 HTTP 服务（原有，不带保证金）
python3 -I run_tour_server.py --host 127.0.0.1 --port 8090
# 巡展 + 模拟保证金 + 本地数据目录持久化（重启恢复）
python3 -I run_tour_server.py --host 127.0.0.1 --port 8090 \
  --deposit-config deposit_demo.json --data-dir ./data_deposit
# 或同端口同时挂载拼炉、巡展与保证金接口
python3 -I run_all_server.py --host 127.0.0.1 --port 8080 \
  --deposit-config deposit_demo.json --data-dir ./data_deposit

# 一键 curl 演示（自动起停；保证金脚本内含金额断言与同目录重启校验）
bash demo_http.sh 8080
bash demo_tour_http.sh 8090
bash demo_deposit_http.sh 8091
```

## 业务规则实现要点

### 1. 排程（开工前）

- **占格与方向**：每件有相对坐标形状、允许方向数（顺时针 90° 旋转，重复形状去重）、
  候选锚点；摆位必须整体落在有限格内。
- **预估分级**：取摆位占用格中**最低**估计读数套入夹具分级边界
  （K1：读数 ≥80→3 级，≥65→2 级，≥50→1 级，否则未知）。
  占用格中**任一格缺估计 → 预估未知，不满足最低等级**（K1 的 (4,3) 即缺估计格）。
- **优化目标（字典序）**：
  1. 合格入选件数最多；
  2. 件数相同时，入选件**最低预估等级之和**最大；
  3. 仍相同时，按排序后的 `(件 ID, 摆位编号)` 键取最小，保证结果唯一可复现。
- **约束**：
  - 同炉件占格不得重叠；
  - 同一作者入选件数 ≤ 该炉整数配额（上限）；
  - 釉料禁配为**对称表**，且**只禁止四邻接（共边）的两件**；
    对角接触、相距至少一格都不禁止。
- **解释**：`GET /api/schedule` 的 `explanations` 给出每个未入选件/被排除摆位的
  原因码与细节（低于最低级、缺估计未知、配额已满、釉料四邻接冲突、无合格摆位等）。
- **预估不是最终等级**：所有分级响应同时返回 `predicted_level` 与实际 `grade` 并加注说明。

### 2. 实际确认与见证

- **一件只接受一次**本炉最终摆位确认（重复确认返回 409 `ALREADY_CONFIRMED`），
  确认时再次校验与已确认件不重叠。
- 实测见证按 **(炉次, 格, 所需见证类型)** 关联；同一键首次登记后
  **原样片身份固定**，不得改挂其他样片（409 `WITNESS_IDENTITY_FIXED`），
  读数变化只能走有号订正。
- **实际分级**：该件全部必需格的有效读数齐全才按最小读数分级；
  任一缺失/失效 → 等级 `unknown`。
- **有号订正**：运营对同炉某一见证类型发起，带连续序号（seq）。
  支持 `delta`（整数增减）、`set`（直接设定，可把失准读数恢复）、
  `nullify`（置失效 → 未知）。订正只影响**实际使用该类型样片的已确认件**。

### 3. 外借与追查

- 借出前按**本次判定**核验：实际等级未知或低于该件最低等级 → 拒绝
  （409 `LOAN_REQUIREMENT_NOT_MET`）。
- 借出成功即**冻结认可等级**与当时的实测证据版本。
- 每次订正后重算受影响件：新等级低于该外借凭证的冻结等级、或变为未知时，
  为对应**单次外借**创建追查；比较基准始终是**凭证冻结等级**，
  **不与上次校正后的等级比较**。
- 等级恢复后**不删除**既有追查；同一凭证对同一订正**不重复开单**。
- **并发一致性**：所有读写在同一把可重入锁内完成；外借不推进证据版本号，
  并发借出与订正要么看到订正前、要么看到订正后的完整证据，
  响应中的 `evidence_version` 可用于核对（见 `tests/test_concurrency.py`）。

## HTTP 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/kiln` | 炉次配置、估计读数（含缺格）、分级边界、全部候选摆位与预估 |
| GET | `/api/schedule` | 排程结果、目标值、tie-break 键、未入选解释 |
| POST | `/api/confirmations` | 确认最终摆位 `{piece_id, placement_id}` |
| GET | `/api/confirmations` | 已确认摆位列表 |
| POST | `/api/witness` | 登记见证 `{cell:[x,y], witness_type, sample_id, reading}` |
| GET | `/api/witness` | 见证列表（含基础读数与订正后有效读数、证据版本） |
| POST | `/api/corrections` | 有号订正 `{witness_type, kind: delta\|set\|nullify, value, reason}` |
| GET | `/api/corrections` | 订正流水 |
| GET | `/api/pieces/{id}/grade` | 实际分级（必需格、样片、有效读数、缺失格、是否达标） |
| POST | `/api/loans` | 创建外借 `{piece_id}`（达标才放行，冻结等级） |
| GET | `/api/loans` | 外借凭证列表 |
| GET | `/api/loans/{loan_id}/traces` | 该次外借的追查单 |

错误统一为 `{"error": "CODE", "detail": "..."}`，HTTP 状态码 400/404/409/500。

---

# 巡展预订服务（Tour，`/api/tour`）

馆方提交 `booking_id / venue / pickup_at / due_at / booths[]`；每个展位
`{booth_id, acceptable:[器物 ID...], min_grade}`。时间均为整数模拟时钟时刻，
世界 T1 起点 `now=1000`，时钟**只向前**推进。模拟世界给出每件器物的
**初始库位**（`initial_venue`）、**可调拨时刻**（`transfer_ready_at`）、
**自身外借门槛**（`artifact_loan_min_level`）与当前实测等级。

## 巡展业务规则实现要点

### 1. 受理与闸门

- 校验：取件不得早于当前时钟（`PICKUP_BEFORE_NOW`）；应还严格晚于取件
  （`BAD_TIME_RANGE`）；展馆/器物 ID 必须存在；预订内展位号唯一；
  `min_grade` 为非负整数；同一预订号重复提交 → `BOOKING_EXISTS`。
- **受理闸门**：新预订只有在“它自己 + 当前所有已配齐（`complete=true`）的
  待交接预订”能被联合方案全部配齐时才受理；联合求解时不锁定旧安排，
  **可以一起换件**（保留旧用件只是同分时的第三优先级）。
  不通过 → 409 `BOOKING_NOT_FEASIBLE`，附带 `would_complete /
  previously_complete / shortages` 诊断，被拒单以 `rejected` 留痕，
  既有方案不变。

### 2. 配器约束与接续物流

- 每个展位恰好一件器物；同一件器物在同一时刻不得占两个展位
  （同一预订内注入分配去重；时间重叠的预订经时间链检查互斥）。
- 双重等级门槛：器物当前实测等级必须 **≥ 展位 `min_grade`** 且
  **≥ 器物自身 `artifact_loan_min_level`**；`unknown` 不满足任何门槛。
- 每件器物维护一条“供给段”状态 `(最早可再用时刻, 所在展馆)`：
  - 未借过：`(transfer_ready_at, initial_venue)`；
  - 有未归还凭证且未逾期：`(loan.due_at, loan.venue)`——预排可按
    **未逾期借件的应还时刻**接续；
  - 到期未还（`now > due_at`）：供给链**断开**（`None`），在实际归还前
    不能再排入任何未来预订；
  - 已实际归还：`(returned_at, return_venue)`——按归还展馆与归还时刻重建调拨。
- 接续可行性统一为 `pickup_at >= free_at + travel(from_venue, to_venue)`：
  **同馆 `travel=0`，还件与取件可排在同一时刻**（边界相等放行）；
  跨馆使用配置调拨矩阵（T1：V1↔V2=30、V1↔V3=60、V2↔V3=45）。

### 3. 重排目标（字典序，结果唯一可复现）

退订、时钟推进、实测等级订正、实际归还四个事件后，对所有
**未交接且未错过取件时刻**（`pickup_at >= now`；时钟越过 `pickup_at`
时预订置 `expired`）的预订全局重排：

1. 配齐的**套数（预订数）最多**；
2. 套数相同时，按受理序号从早到晚的配齐向量优先（**先保住较早受理的预订**）；
3. 再最大化与上一次方案 `(booking_id, booth_id) -> artifact_id` 相同的用件数；
4. 仍打平，按排序后的 `(booking_id, booth_id, artifact_id)` 元组取最小。

优化器为按取件时刻回溯的精确枚举 + 上界剪枝；`tour_scheduler.brute_force_solve`
用独立 `itertools` 朴素枚举在多组场景（含争用、换件、等级变化、逾期断供）
下校验最优键与分配完全一致。

- **缺件单持续有效**：受理后因订正等变缺件的预订仍为 `pending`，
  查单返回逐展位 `candidate_checks`（等级/物流/断供原因码）；
  只有时钟推进到 `pickup_at < now` 才失效。

### 4. 整套交接（原子）与外借凭证

- 入口 `POST /api/tour/bookings/{id}/handover`，要求 `now >= pickup_at`
  （时钟已推进到取件时刻；越过取件时刻的单已 `expired`）。
- 交接前在同一把锁内按**当前库存与实测等级**逐展位复校全部条件
  （两级等级、器物无未归还凭证、调拨已到位）；任一展位失败 →
  409 `HANDOVER_NOT_FEASIBLE` 附 `failures`，**整套不动**：不生成凭证、
  不改库存、不改安排。
- 全部通过才一次性提交：预订置 `handed_over`，**逐件**生成一张现有形态的
  外借凭证（`LOAN-<hex>`，含 `frozen_level`、`booking_id/booth_id`、
  展馆、取件/应还时刻；视图同时给 `piece_id` 别名）。
- 重复交接 → 409 `ALREADY_HANDED_OVER`（响应附带既有凭证），不再开单。
- 已交接器物保持外借；`POST /api/tour/corrections` 对单件做
  `delta/set/nullify` 有号订正（序号全局连续，等级演进语义同拼炉订正）：
  订正后等级低于某张凭证的**冻结等级**或变为未知时，为该凭证开追查
  （`TRACE-<hex>`，比较基准始终是冻结等级）；同一凭证同一订正不重复开单；
  恢复不删既有追查；一张器物的多张历史凭证各自独立触发。

### 5. 逐件归还与并发顺序

- `POST /api/tour/returns {artifact_id, venue?}` 按件确认在交接展馆实际归还
  （`venue` 不匹配 → 409 `RETURN_VENUE_MISMATCH`）；归还时刻取当前模拟时钟，
  随后按 `(归还馆, 归还时刻)` 重排调拨。
- 无未归还凭证时再归还 → 409 `ALREADY_RETURNED`，不重复释放库存。
- 同馆同一时刻的“归还→下一单取件”在排程中允许；实际操作须先确认归还、
  再调交接（两个调用在同一时钟时刻按事件序号排序，测试覆盖该顺序与原子失败）。
- 所有服务方法在同一把 `RLock` 内完成；每个变更追加连续序号的
  `TourEvent`（`GET /api/tour/events`）。并发预订/交接/归还/订正的结果
  对应同一条可解释的串行处理顺序；并发测试验证重复交接/归还恰好一次生效、
  订正序号连续且追查对不重复、事件序号 `1..N` 连续。

## 巡展 HTTP 接口（前缀 `/api/tour`）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/tour/health` | 存活探针 |
| GET | `/api/tour/state` | 世界时钟、展馆、调拨矩阵、全部器物档案与当前库存/等级/供给状态 |
| GET | `/api/tour/clock` | 当前模拟时钟 |
| POST | `/api/tour/clock/advance` | 推进时钟 `{to:int}` 或 `{by:正整数}`（只向前）；返回过期单与新方案 |
| POST | `/api/tour/bookings` | 提交预订（受理闸门 + 联合重排），201 返回预订视图与方案 |
| GET | `/api/tour/bookings` | 全部预订（含 rejected/cancelled/expired/handed） |
| GET | `/api/tour/bookings/{id}` | 查单：当前整套安排（含物流接续）或逐展位缺件诊断 |
| POST | `/api/tour/bookings/{id}/cancel` | 取消尚未交接的预订并重排 |
| POST | `/api/tour/bookings/{id}/handover` | 预约取件时刻整套原子交接，逐件生成凭证 |
| POST | `/api/tour/returns` | 逐件确认实际归还 `{artifact_id, venue?}` |
| GET | `/api/tour/artifacts` | 同 `/state` 的器物清单 |
| GET | `/api/tour/artifacts/{id}` | 单件器物档案、有效等级、库存与供给段 |
| POST | `/api/tour/corrections` | 实测等级有号订正 `{artifact_id, kind:delta\|set\|nullify, value, reason}` |
| GET | `/api/tour/corrections` | 订正流水与下一序号 |
| GET | `/api/tour/plan` | 当前全局最优方案、目标值、tie-break 键与缺件解释 |
| GET | `/api/tour/loans` | 巡展外借凭证列表（含归还状态） |
| GET | `/api/tour/loans/{loan_id}/traces` | 该凭证的追查单 |
| GET | `/api/tour/events` | 全局处理顺序流水（连续事件序号） |

错误同样为 `{"error": "CODE", "detail": "..."}`，部分 409 带结构化 `extra`
（如 `failures`、`shortages`、`would_complete`、`loans`）。

---

# 模拟保证金结算（Deposit，`/api/tour/deposit`）

保证金是巡展服务的**可选**能力，用整数金额与本地模拟账户实现，不接真实支付。
启用方式二选一（可同时使用）：

- HTTP 启动加 `--deposit-config deposit_demo.json`：加载出资方账户初始余额与
  每件器物的 `deposit`（押金额）/ `late_fee_per_unit`（每超时单位迟还费）；
  配置必须覆盖世界中的全部 14 件器物，金额为非负整数（布尔不算整数）。
- 服务构造 `TourService(deposit_config=cfg, data_dir=...)` /
  `build_tour_server(..., deposit_config=cfg, data_dir=...)`。
- 加 `--data-dir <dir>` 后，全部状态以单个 `tour_state.json` 原子快照持久化；
  重启时从同一目录恢复（保证金配置也随快照保存，不传配置也能恢复；
  若显式传入的配置与快照不一致会直接报错）。

`deposit_demo.json` 内置两个共同出资方：`F-V1` 青瓷馆展馆与 `F-SP` 陶协赞助方，
各 200000 初始余额；14 件器物押金 500–1800、迟还费率 25–90/单位。
`tests/test_tour_deposit.py::DepositConfigTests` 校验该 JSON 与
`build_demo_deposit_config()` 完全一致。

## 保证金业务规则实现要点

### 1. 授权（交接前，最后一次有效操作为准）

- `POST /api/tour/deposit/authorize` `{request_id, booking_id, funder_id, cap}`
  设置/覆盖某 `(预订, 出资方)` 的授权上限（非负整数）；
  `POST /api/tour/deposit/revoke` `{request_id, booking_id, funder_id}` 撤销。
- 同一键的新操作覆盖旧状态（`active cap` 或 `revoked`）；查询见
  `GET /api/tour/deposit/authorizations` 与 `GET /api/tour/deposit/accounts/{funder_id}`。
- 仅 `pending` 预订可授权/撤销；已交接/取消/过期/拒单 → 409
  `AUTHORIZATION_BOOKING_NOT_PENDING`；未知出资方 → 404 `FUNDER_NOT_FOUND`。
- **授权本身不占余额**：账户只有在交接占款时才从 `available` 转入 `occupied`；
  同一账户可对多笔预订各持一笔独立授权（授权上限按预订分别适用）。

### 2. 整套交接的顺序分担（原子、可手算）

交接仍先走原有物理预校验（等级、库存、调拨）；通过后、发出 `HANDOVER` 事件前，
保证金账本做**纯规划**：

1. 展位按 `booth_id` 字典序排序，逐张凭证留足该器物固定押金 `deposit`；
2. 每张凭证内，出资方按 `funder_id` 字典序排序，依次取
   `take = min(押金剩余, 该预订该方授权剩余上限, 账户可用余额)`；
3. 同一 `(预订, 出资方)` 的授权上限跨该预订全部凭证累计（`cap_used` 局部投影）；
   账户可用余额则投影本笔交接内已分配的前序凭证——**已占资金对其他预订不可用**；
4. 任一凭证分摊后仍有缺口 → 409 `DEPOSIT_FUNDING_INSUFFICIENT`，
   `extra.failures` 带逐展位 `required_deposit/uncovered_amount/funder_candidates`
   （含各方授权状态、授权剩余、可用余额）。规划不触碰账本，因此
   **整套不交接、不生成凭证、不发 HANDOVER 事件、不占款**；
5. 全部凑齐后才在同一把锁内提交：按展位顺序生成 `LOAN-*` 凭证，
   固化每张凭证的 `DepositTerms`（押金、迟还费率、按出资顺序的
   `allocations[{funder_id, reserved_amount}]`），并把各份额从
   `available` 转入 `occupied`；追加 `DEPOSIT_RESERVED` 事件。

手算样例（测试与 `demo_deposit_http.sh` 同构）：BK 两展位
`B01→T01(押1200/费60)`、`B02→T02(押900/费45)`；授权
`F-SP cap=1500`、`F-V1 cap=2000`（出资方 ID 序 `F-SP < F-V1`）：

- T01：`F-SP 1200`（其授权已用 1200/1500）；
- T02：`F-SP 再担 300`（授权用满 1500），`F-V1 担 600`。
- 交接后账户：F-SP 可用 198500/占用 1500；F-V1 可用 199400/占用 600。

### 3. 归还与验收

- 实物仍走 `POST /api/tour/returns` 逐件归还（支持 `request_id` 幂等）；
  **归还完全不移动押金**（测试断言归还前后账户视图逐字段相等）。
- `POST /api/tour/deposit/loans/{loan_id}/inspections`
  `{request_id, damage_amount}` 在归还后按凭证登记损伤金额（非负整数，0 无损；
  未归还 → 409 `LOAN_NOT_RETURNED`）。
- 结算前可多次提交，验收记录按处理顺序追加留痕，**最后一条为有效结果**；
  已结算凭证再提交新验收（新请求号）→ 409 `LOAN_SETTLED`。

### 4. 逐凭证结算与退款（应赔/实扣分列）

`POST /api/tour/deposit/loans/{loan_id}/settle` `{request_id}`：

- 前置：凭证存在（404 `LOAN_NOT_FOUND`）、已归还（409 `LOAN_NOT_RETURNED`）、
  已有验收（409 `LOAN_NOT_INSPECTED`）、未结算（新请求号 → 409
  `LOAN_ALREADY_SETTLED`，`extra.settlement` 附原回执）。
- 实际超时量 `overdue_units = max(0, returned_at - due_at)`（整数时钟 tick；
  恰在应还时刻为 0）；`late_fee_amount = overdue_units * 固定迟还费率`；
  `claimed_amount（应赔）= late_fee_amount + 最后有效损伤金额`；
  `deducted_amount（实扣）= min(claimed_amount, deposit)`；
  `refunded_amount = deposit - deducted_amount`。
- 扣款严格按交接时固定的**原出资方顺序**遍历各份额：
  每方 `deducted = min(本次待扣剩余, 该方 reserved_amount)`，
  `refunded = reserved - deducted`；账本上把该份额从 `occupied` 全额释放，
  退款计入 `available`，实扣计入该账户 `deducted_total`（累计赔付）。
  每张回执 `lines[]` 逐方列出 `reserved/deducted/refunded`。
- 账户守恒恒等式（测试逐账户断言 `conservation_ok`）：
  `initial_balance = available_balance + occupied_amount + deducted_total`。
- 结算后回执与验收/出款结果固定；同请求号重放返回原回执，不二次扣款。
- 库存重新可供仍由原有归还→重排规则处理；旧凭证是否结清互不影响；
  同一器物的后续借次产生**新凭证、新固定条款、新占款与新验收/结算**
  （`test_later_borrow_has_independent_...` 完整走了两个借次）。

### 5. 请求号幂等与并发顺序

- 六类操作支持请求号：授权 `authorize`、撤销 `revoke`、交接 `handover`、
  归还 `return`、验收 `inspect`、结算 `settle`（请求体字段 `request_id`）。
- 请求流水 `requests` 以请求号为键，记录操作类型、业务内容 SHA-256 指纹
  （规范化 JSON：排序键、紧凑分隔；不含请求号自身）、首次响应或原错误
  （含结构化 `extra`）与当时事件序号/时钟，并与业务状态在**同一份快照**内持久化。
- 同请求号重送且操作/内容一致 → 返回首次业务结果（成功响应或原 `ApiError`，
  含失败结果也缓存，例如先结算未归还凭证会缓存 `LOAN_NOT_RETURNED`，
  之后即使已归还，同号重送仍得原失败；新请求号才可继续）。
- 同请求号但操作或内容不同 → 409 `REQUEST_ID_CONFLICT`
  （`extra` 带前后操作与指纹）；`request_id` 非字符串/空白 → 400 `BAD_REQUEST_ID`。
- 所有服务方法仍在同一把 `RLock` 内完成；并发同号请求只有一个执行，其余回放；
  并发争用同一余额（多笔预订同时交接）、同一凭证（并发结算/验收）、
  同一授权键时，账与实物记录必然对应同一条串行处理顺序，事件序号连续。
  并发测试覆盖：12 线程不同请求号结算恰好一次出款、8 线程同号结算全回放同一回执、
  10 线程并发验收最后串行者生效、4 笔预订争用 1000 余额（押金各 700）
  恰好一笔成功且占用 700、12 线程并发授权最后写与最后一条事件一致。

### 6. 本地持久化与中断原子性

- 数据目录布局：`<data_dir>/tour_state.json`（正式快照）+
  写入中的 `tour_state.json.tmp`（崩溃残留，加载时忽略）。
- 每次变更在锁内提交内存状态后：写临时文件 → `flush + fsync` →
  `os.replace` 原子改名 → fsync 目录。快照包含世界时钟、全部预订/凭证/追查/
  订正/事件/方案/库存段/请求流水，以及保证金配置、账户、授权、条款、
  验收历史与结算回执。
- 因此进程在交接或结算处理期间中断（测试用子进程在“临时快照已写、
  rename 前”`os._exit(99)` 模拟），恢复后正式快照只可能是上一笔完整状态
  （目标操作尚未生效：无新凭证/无占款/无结算）或新快照（整笔已生效）；
  `tests/test_tour_deposit.py` 的两个子进程用例分别验证交接中断后
  可凭新请求号完成、结算中断后凭证仍未结清且资金仍占用、恢复后结算只移动一次资金。

## 保证金 HTTP 接口（前缀 `/api/tour/deposit`）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/tour/deposit/config` | 保证金开关、币种、出资方账户与 14 件器物押金/费率；未启用时返回 `{"enabled": false}` |
| GET | `/api/tour/deposit/accounts` | 全部模拟账户：初始/可用 `available_balance`/占用 `occupied_amount`/累计实扣 `deducted_total`/守恒标记 |
| GET | `/api/tour/deposit/accounts/{funder_id}` | 单账户详情与其全部授权记录 |
| GET | `/api/tour/deposit/authorizations` | 全部 `(预订,出资方)` 最新授权（含 status/cap/请求号/事件序号） |
| POST | `/api/tour/deposit/authorize` | 设置授权上限 `{request_id, booking_id, funder_id, cap}` → 201 授权视图+账户 |
| POST | `/api/tour/deposit/revoke` | 撤销授权 `{request_id, booking_id, funder_id}` → 201 |
| GET | `/api/tour/deposit/bookings/{booking_id}` | 整套保证金视图：授权 + 按展位排序的逐凭证条款/验收/结算 |
| GET | `/api/tour/deposit/loans` | 全部凭证的保证金摘要（押金、是否归还/验收/结清、应赔/实扣/退回） |
| GET | `/api/tour/deposit/loans/{loan_id}` | 单凭证：固定出资明细、全部验收历史与最新有效验收、结算回执逐方行 |
| POST | `/api/tour/deposit/loans/{loan_id}/inspections` | 登记损伤 `{request_id, damage_amount}` → 201 |
| POST | `/api/tour/deposit/loans/{loan_id}/settle` | 结清凭证 `{request_id}` → 201 回执 + 凭证详情 + 最新账户 |

原有 `/api/tour/loans` 与交接响应在启用保证金时会额外带 `deposit`/
`deposit_summary` 字段；未启用时响应形状与旧版完全一致。
保证金错误码：`DEPOSIT_NOT_ENABLED`(409)、`BAD_DEPOSIT_CONFIG`(400)、
`DEPOSIT_CONFIG_NOT_FOUND`(400)、`FUNDER_NOT_FOUND`(404)、`BAD_AMOUNT`(400)、
`BAD_REQUEST_ID`(400)、`REQUEST_ID_CONFLICT`(409)、
`AUTHORIZATION_BOOKING_NOT_PENDING`(409)、`DEPOSIT_FUNDING_INSUFFICIENT`(409)、
`LOAN_NOT_FOUND`(404)、`LOAN_NOT_RETURNED`(409)、`LOAN_NOT_INSPECTED`(409)、
`LOAN_SETTLED`(409)、`LOAN_ALREADY_SETTLED`(409)。

---

## 巡展模拟数据 T1 关键场景

- T08（V1，可调拨 1020）→ V2 调拨 30：取件 1040 窗口不足被拒、取件 1060 恰好可达；
- T13（V3，等级 1、自身门槛 1）跨馆 V3→V2 调拨 45，为 BK-2002 展位供件；
- T01 经 BK-2001（V1 1100–1200）应还时刻 1200 同馆接续 BK-2004（取件 1200）；
- T09 实测 1 低于自身外借门槛 2、T11 实测 2 低于自身门槛 3，正常排程不可用；
- 演示脚本 `demo_tour.py` / `demo_tour_http.sh` 完整走查：受理→拒单诊断→
  取消→交接→降级追查→复校→同刻归还/交接→逾期断供→归还重建调拨→事件流水。

## 模拟数据 K1 关键场景

- (4,3) 缺估计 → P3 摆到该格时预估未知；
- P2 蓝釉与 P1 红釉合格摆位四邻接 → 釉料禁配拦截（同表的非邻接情形不拦截）；
- Alice 配额 1：P1 入选后 P8 被配额拦截；
- P7 唯一候选读数 50 → 预估 1 级，低于所需 3 级，无合格摆位；
- 订正流水演示降级开单、连续降级各自开单、恢复不删单、nullify 变未知。

## 测试覆盖

合计 **120 个 unittest**，`python3 -I run_tests.py` 一键发现并运行
（`tests/test_*.py`），无随机性依赖、可复现：

拼炉部分（原有 38 个）：

- `test_geometry_grading.py`：旋转、候选位置约束、四邻接 vs 间隔、对称禁配、分级边界、缺格未知。
- `test_scheduler.py`：确定性、最优件数与等级和、约束成立、解释原因码，
  并用**独立朴素枚举**暴力验证最优性。
- `test_service_flow.py`：单次确认、身份固定、实际分级、订正作用域、
  冻结比较基准、恢复不删单不重复开单、未知拒借、多次外借独立冻结。
- `test_concurrency.py`：20 线程并发借出证据一致、8 线程并发订正串行化且追查不重复。
- `test_http_api.py`：真实起服的端到端 HTTP 流程与错误码。

巡展部分（原有 46 个）：

- `test_tour_scheduler.py`（15 个）：规范键最小、保留用件 tie-break、
  早受理优先、套数优先于受理序、重复求解确定性；同馆同时刻还/取接续、
  跨馆调拨边界、三馆链式调拨、未逾期借件按应还接续、逾期断供、
  两级等级门槛；并在 4 组混合/争用/等级变化/逾期场景下用
  `brute_force_solve` 独立 `itertools` 枚举校验最优键与分配。
- `test_tour_service_flow.py`（22 个）：全部入参校验与错误码；
  受理闸门（争用拒单、联合换件、拒单诊断）；取消重排；
  时钟边界与过期失效；交接成功逐件凭证、重复交接 409、
  未配齐拒交接、原子失败（器物仍在外借）与同刻“先归还后交接”顺序、
  逾期断供→归还恢复、归还馆不匹配；订正追查（冻结基准、连续降级、
  恢复不开单、nullify 开单、第二张凭证同样触发）、订正改派；
  事件序号连续与查询 404。
- `test_tour_http.py`（4 个）：真实 HTTP 全流程（受理/拒单/校验/
  推进/交接/重复拦截/订正追查/归还/事件流水/坏 JSON/404）、取消端点，
  以及**综合服务**同端口共存与两套外借入口分离（`/api/loans` 不认 T01）。
- `test_tour_concurrency.py`（5 个）：16 线程重复交接恰好一张凭证集、
  12 线程独立预订全部受理且方案一致、8 线程并发订正序号连续与追查对唯一、
  10 线程重复归还恰好一次、14 线程混合操作下事件序号连续且最终方案
  通过独立时间链重放与等级复核。

保证金部分（新增 36 个，`test_tour_deposit.py`）：

- 配置（4 个）：`deposit_demo.json` 与内置配置逐字段一致且覆盖 14 件器物、
  非法配置/覆盖校验/缺文件、未启用时原有用法不变。
- 分担与授权（8 个）：展位 ID+出资方 ID 顺序的手算分担与固定条款、
  授权不占余额、最后有效覆盖且旧请求号回放历史结果、整套授权上限跨展位累计、
  撤销后拦截→重新授权成功、单件缺口与“第一件已暂定仍整套回滚”的原子失败、
  同一账户多笔预订与占用不可复用的余额序列。
- 验收与结算（7 个）：完整手算结算（超时量/迟还费/损伤/应赔/实扣/逐方扣款退回）、
  归还不动押金、恰在应还时刻超时为 0、验收最后有效且历史留痕、
  未归还/未验收守卫、结清后验收与出款固定、后续借次独立占款与结算。
- 幂等（4 个）：六类操作同请求号重放原结果（含撤销）、同号改内容/改操作
  一律 `REQUEST_ID_CONFLICT`、坏请求号、失败结果也缓存并回放。
- 持久化与崩溃（3 个）：同数据目录重启后资金/巡展/验收/请求/事件全恢复且
  跨重启重放同回执、配置不一致拒绝、**子进程**在交接/结算提交点崩溃后
  恢复只见“尚未生效/未结清”并可继续完成。
- 并发（5 个）：8 线程同号结算只出一张回执且全回放、12 线程异号结算
  恰好一次出款且资金守恒、10 线程并发验收最后串行者生效、
  4 笔预订争用同一余额恰好一笔成功且账实对应同一顺序、
  12 线程并发授权最后写与事件顺序一致。
- HTTP（5 个）：真实服务的配置/账户/404、完整保证金 HTTP 流程
  （授权→冲突→交接幂等→归还→验收覆盖→结算→重放/锁定→账户）、
  综合服务同时提供 `/api/kiln` 与 `/api/tour/deposit`、
  未启用保证金时 deposit 路由 409 而巡展受理照常。

可复现的端到端模拟演示：`bash demo_deposit_http.sh 8091`
（自动起停服务、断言全部金额与状态码、中途以同一数据目录重启并校验恢复）；
原有巡展演示 `bash demo_tour_http.sh 8090` 与拼炉演示 `bash demo_http.sh 8080`
继续可用。
