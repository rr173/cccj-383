# 陶艺协会 · 拼炉判级与巡展预订模拟服务

纯 Python 标准库实现（无第三方依赖），包含两套相互独立、可同端口共存的模拟业务：

1. **拼炉与样片判级**（原有）：拼炉排程、预估/实际分级、有号订正、外借冻结与追查；
2. **巡展预订**（新增，`kiln_svc/tour_*`）：馆方预订受理闸门、只向前模拟时钟与模拟库存、
   跨馆调拨接续、字典序全局重排、取件时刻整套原子交接、逐件外借凭证与订正追查、
   逐件归还与逾期断供，以及并发串行化的可解释处理顺序。

所有数据均为模拟数据。两套库存与外借入口分离：巡展器物的外借只走交接入口
`POST /api/tour/bookings/{id}/handover`，拼炉件仍走原有 `POST /api/loans`。

## 目录结构

```
kiln_service/
├── kiln_svc/
│   ├── models.py        # 领域模型（炉次、件、摆位、分级边界、排程结果）
│   ├── geometry.py      # 形状旋转、摆位生成、重叠/四邻接/釉料禁配判定
│   ├── grading.py       # 预估分级与实际分级
│   ├── scheduler.py     # 排程优化（回溯枚举 + 剪枝）与未入选解释
│   ├── service.py       # 应用服务（锁、确认、见证、订正、外借、追查）
│   ├── http_app.py      # 拼炉标准库 ThreadingHTTPServer JSON 接口
│   ├── mock_data.py     # 手工设计的模拟炉次 K1（6x6）
│   ├── tour_models.py   # 巡展领域模型（预订/展位/器物/方案/凭证/追查/事件）
│   ├── tour_data.py     # 巡展模拟世界 T1（3 馆、调拨矩阵、14 件器物）
│   ├── tour_scheduler.py# 巡展配器优化器（时间链回溯 + 字典序目标 + 朴素暴力校验器）
│   ├── tour_service.py  # 巡展应用服务（时钟、受理闸门、重排、交接、归还、追查、事件流）
│   └── tour_http.py     # 巡展 HTTP 接口与“拼炉+巡展”同端口综合服务
├── tests/               # 84 个 unittest（含朴素枚举校验、并发、HTTP 集成）
├── run_server.py        # 拼炉 HTTP 服务入口
├── run_tour_server.py   # 巡展 HTTP 服务入口（默认 8090）
├── run_all_server.py    # 同端口综合服务入口（拼炉 + 巡展，默认 8080）
├── run_tests.py         # 测试入口
├── demo_inprocess.py    # 拼炉进程内全流程演示
├── demo_http.sh         # 拼炉 curl 全流程演示（自动起停服务）
├── demo_tour.py         # 巡展进程内全流程剧情演示
└── demo_tour_http.sh    # 巡展 curl 全流程演示（带状态码断言，自动起停服务）
```

## 快速开始

```bash
# 测试（可复现，无随机性依赖；ID 中含随机串的只有外借/追查单号）
python3 -I run_tests.py -v

# 进程内演示（拼炉 / 巡展）
python3 -I demo_inprocess.py
python3 -I demo_tour.py

# 拼炉 HTTP 服务（原有）
python3 -I run_server.py --host 127.0.0.1 --port 8080
# 巡展 HTTP 服务（新增）
python3 -I run_tour_server.py --host 127.0.0.1 --port 8090
# 或同端口同时挂载两套接口
python3 -I run_all_server.py --host 127.0.0.1 --port 8080

# 一键 curl 演示（自动起停，巡展脚本内含状态码断言）
bash demo_http.sh 8080
bash demo_tour_http.sh 8090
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

合计 **84 个 unittest**，`python3 -I run_tests.py` 一键发现并运行
（`tests/test_*.py`），无随机性依赖、可复现：

拼炉部分（原有 38 个）：

- `test_geometry_grading.py`：旋转、候选位置约束、四邻接 vs 间隔、对称禁配、分级边界、缺格未知。
- `test_scheduler.py`：确定性、最优件数与等级和、约束成立、解释原因码，
  并用**独立朴素枚举**暴力验证最优性。
- `test_service_flow.py`：单次确认、身份固定、实际分级、订正作用域、
  冻结比较基准、恢复不删单不重复开单、未知拒借、多次外借独立冻结。
- `test_concurrency.py`：20 线程并发借出证据一致、8 线程并发订正串行化且追查不重复。
- `test_http_api.py`：真实起服的端到端 HTTP 流程与错误码。

巡展部分（新增 46 个）：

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
