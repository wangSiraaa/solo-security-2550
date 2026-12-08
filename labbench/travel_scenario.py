"""新台分段行程 + 独立值班联锁的完整剧情与内置断言。

剧情对应题面同一次交接压力：

1. 旧台 bench_a 中断并签交席（仍需接席）→ 实训侧落 ``handoff_takeover_pending``
   转运凭据，定位占用 AREA_OLD_DOCK 锚点 G5。
2. 学员正式放弃 → 仓中 ``known_issues/released.py`` 的检查路径：交席回单结清为
   abandoned，样件留旧台取件位等待取走 → 落 ``exercise_abandoned_awaiting_pickup``。
3. 早先的同人核身 + 终了回单照旧：bench_b 重新同持/到场示证开席、完成全部工序、
   幂等退席 → 落 ``exercise_completed``（轨外封存区）。
4. 控制侧四块独立控制板分别验证：
   a. 压力下安全班先行“与旧区物理隔离的短程”，臂逐格真实走到 G3；
   b. 取走占位件后，未知车道 G6  fail-closed，复勘 + 开门 + 授权后整程走到 G8；
   c. 合法完成件重新进入共享区 G5，整程试运行在 G4 被真实止动；
   d. 负责岗位换成无权启用临时行程的文员，短程启用被授权联锁拒绝，臂保持 G0。
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any, Callable

from .errors import AuthorizationDenied, MotionInterlock
from .lab import Lab
from .scenarios import issue_correct_bundle
from .transfer import (
    KIND_ABANDONED,
    KIND_COMPLETED,
    KIND_HANDOFF_PENDING,
    TransferLedger,
    TrainingTransferOffice,
    reconcile_ledger_with_board,
)
from .travel import (
    AUTHORITY_ENABLE_TEMPORARY,
    CELL_IDS,
    ControlSite,
    TravelController,
)

Logger = Callable[[str], None]


def _no_log(_: str) -> None:
    pass


WP_ABANDONED = "WP-OLD-ABANDON-01"
WP_COMPLETED = "WP-COMPLETED-B-02"
SAFETY_LEAD = "person_safety_lead"
OPERATOR = "person_operator"
CLERK = "person_clerk"


def _expect_motion_interlock(action: Callable[[], Any], code: str, label: str, log: Logger) -> MotionInterlock:
    try:
        action()
    except MotionInterlock as exc:
        if exc.reason_code != code:
            raise AssertionError(
                f"{label}：联锁原因码应为 {code}，实际 {exc.reason_code}；blockers={exc.blockers}"
            )
        log(f"    联锁符合预期：{label} —— {exc.reason_code}（{exc}）")
        return exc
    raise AssertionError(f"{label} 必须触发行程联锁止动")


def _expect_auth_denied(action: Callable[[], Any], label: str, log: Logger) -> AuthorizationDenied:
    try:
        action()
    except AuthorizationDenied as exc:
        log(f"    授权拒绝符合预期：{label} —— {exc}")
        return exc
    raise AssertionError(f"{label} 必须被值班授权核对拒绝")


def run_travel_scenario(
    root: str | Path,
    *,
    mode: str = "holder",
    reset: bool = True,
    log: Logger = _no_log,
) -> dict[str, Any]:
    root = Path(root)
    if reset and root.exists():
        shutil.rmtree(root)
    root.mkdir(parents=True, exist_ok=True)

    log("=== 新台分段行程 / 独立值班联锁剧情 ===")
    log(f"运行目录：{root}")

    # ------------------------------------------------------------------
    # 实训侧：旧台交接压力的真实动作 → 哈希链转运凭据 + 区域定位
    # ------------------------------------------------------------------
    training_root = root / "training"
    lab = Lab.create(training_root / "lab", mode=mode, reset=True)
    cast = lab.seed_named_cast()
    card_ids = [cast["a_card"]["card_id"], cast["b_card"]["card_id"]]

    ledger = TransferLedger(training_root / "transfer_credentials.jsonl")
    office = TrainingTransferOffice(ledger)

    # 动作 A：旧台开席（早先的同人核身流程）、做一道工序后真实中断、签交席。
    nonce_a = lab.bench_a.create_challenge("open")
    bundle_a = issue_correct_bundle(lab, cast, card_ids, "bench_a", nonce_a)
    seat_a, token_a = lab.bench_a.open_seat(
        bundle_a,
        resolve_card=lab.resolve_card,
        verify_identity=lab.verify_identity,
        receipt_book=lab.receipt_book,
    )
    lab.bench_a.start_operation(token_a, sample_code="old-abandoned-sample-v1")
    lab.bench_a.operate_next(token_a)
    seat_a = lab.bench_a.interrupt_operation(token_a, "旧台有人撤回样件，主动中断")
    handoff_code, handoff_view = lab.bench_a.create_handoff_receipt(token_a, "bench_b")
    if handoff_view["status"] != "unsettled" or handoff_view["remaining_steps"] != 3:
        raise AssertionError("中断签交席后回单应为 unsettled 且保留 3 道工序")
    cred_pending = office.record_handoff_pending(
        workpiece_id=WP_ABANDONED, seat=seat_a, handoff=handoff_view
    )
    log(
        f"[T1] 旧台中断并签交席：凭据 #{cred_pending['seq']} {KIND_HANDOFF_PENDING}；"
        f"定位占用 {cred_pending['occupied_area']['area_id']} 锚点 "
        f"{cred_pending['occupied_area']['anchor_cell']}（共享轨段）"
    )

    # 动作 B：学员正式放弃 —— known_issues/released.py 覆盖的修复路径。
    seat_closed, exit_abandon = lab.bench_a.exit_seat(
        token_a, lab.receipt_book, abandon_interrupted=True
    )
    state_a = lab.bench_a.read_state()
    handoff_after = state_a["handoff_receipts"][handoff_view["receipt_id"]]
    if seat_closed["status"] != "closed":
        raise AssertionError("放弃后退席席位必须 closed")
    if seat_closed["operation"]["status"] != "abandoned":
        raise AssertionError("放弃后工序状态必须 abandoned")
    if handoff_after["status"] != "abandoned":
        raise AssertionError(
            f"已放弃样件的交席回单必须结清为 abandoned，实际为 {handoff_after['status']}（误留待交）"
        )
    # 结清后的旧回单不得再被任何新台消费。
    consumed = lab.bench_b.consume_handoff_receipt(
        handoff_code,
        target_bench_id="bench_b",
        expected_card_ids=card_ids,
        new_seat_id="seat-after-abandon-attempt",
    )
    if consumed is not None:
        raise AssertionError("已随放弃结清的交席回单不得再被接手消费")
    cred_abandon = office.record_abandoned(
        workpiece_id=WP_ABANDONED,
        seat=seat_closed,
        handoff=handoff_after,
        exit_receipt=exit_abandon,
    )
    log(
        f"[T2] 学员正式放弃：交席回单 {handoff_view['receipt_id']} 已结清为 "
        f"{handoff_after['status']}；凭据 #{cred_abandon['seq']} {KIND_ABANDONED}；"
        f"工件 {WP_ABANDONED} 留 {cred_abandon['occupied_area']['anchor_cell']} 等待取走"
    )

    # 动作 C：早先的同人核身与终了回单照旧 —— B 台重新示证开席并完成。
    nonce_b = lab.bench_b.create_challenge("open")
    bundle_b = issue_correct_bundle(lab, cast, card_ids, "bench_b", nonce_b)
    seat_b, token_b = lab.bench_b.open_seat(
        bundle_b,
        resolve_card=lab.resolve_card,
        verify_identity=lab.verify_identity,
        receipt_book=lab.receipt_book,
    )
    lab.bench_b.start_operation(token_b, sample_code="legal-completed-sample-v1")
    last_event: dict[str, Any] | None = None
    for _ in range(4):
        last_event, seat_b = lab.bench_b.operate_next(token_b)
        if seat_b["operation"]["status"] == "completed":
            break
    if seat_b["operation"]["status"] != "completed":
        raise AssertionError("B 台应能完成全部四道工序")
    seat_b_closed, final_receipt = lab.bench_b.exit_seat(token_b, lab.receipt_book)
    _, final_receipt_again = lab.bench_b.exit_seat(token_b, lab.receipt_book)
    if final_receipt["receipt_id"] != final_receipt_again["receipt_id"]:
        raise AssertionError("终了退席回单必须幂等")
    cred_completed = office.record_completed(
        workpiece_id=WP_COMPLETED, seat=seat_b_closed, exit_receipt=final_receipt
    )
    log(
        f"[T3] B 台同人核身开席、完成工序（末步 {last_event['code'] if last_event else '?'}，"
        f"累计 {seat_b_closed['operation']['sample']['accumulator']}）；"
        f"终了回单 {final_receipt['receipt_id']} 幂等；凭据 #{cred_completed['seq']} "
        f"{KIND_COMPLETED} → 轨外 {cred_completed['occupied_area']['area_id']}"
    )

    ledger_verification = ledger.verify()
    if not ledger_verification["ok"]:
        raise AssertionError(f"转运凭据哈希链核查失败：{ledger_verification['errors']}")
    log(f"[T4] 转运凭据哈希链核查通过：{ledger_verification['count']} 条，逐条摘要/链可重算")

    # ------------------------------------------------------------------
    # 控制侧：本台区域禁用、在岗授权、臂位置独立核对 + 行程联锁
    # ------------------------------------------------------------------
    site = ControlSite(root / "control")
    audits: dict[str, Any] = {}

    # --- C1：同一次交接压力下，安全班先行与旧区物理隔离的短程（到 G3） ---
    board_short = site.board("short_isolated")
    ctl_short = TravelController(board_short)
    ctl_short.report_lane(
        "G5",
        "occupied",
        source="old_bench_pickup_report",
        occupant_id=WP_ABANDONED,
        credential_id=cred_abandon["credential_id"],
        note="已放弃样件留旧台取件位",
    )
    ctl_short.set_area_state(
        "AREA_OLD_DOCK",
        "disabled",
        reason="handoff_pressure_abandoned_workpiece_at_G5",
        by=SAFETY_LEAD,
    )
    grant_short = ctl_short.enable_segment(
        "seg_short_isolated",
        by_person_id=SAFETY_LEAD,
        purpose="交接压力下先行执行与旧区物理隔离的短程",
    )
    if not grant_short["isolation_report"]["verified"]:
        raise AssertionError("短程物理隔离核验必须通过")
    ctl_short.start_trial("seg_short_isolated", by_person_id=OPERATOR)
    short_path = ["G0"]
    for _ in range(3):
        step = ctl_short.step("seg_short_isolated")
        short_path.append(step["to_cell"])
    arm_short = board_short.read()["arm"]
    if short_path != ["G0", "G1", "G2", "G3"]:
        raise AssertionError(f"短程实际经过格序列异常：{short_path}")
    if arm_short["position_cell"] != "G3" or arm_short["status"] != "completed":
        raise AssertionError("短程试运行后臂应停在 G3 且状态 completed")
    log(
        f"[C1] 正常值班：操作员执行获准短程，模拟臂确实逐格经过 "
        f"{'→'.join(short_path)}，到达第 3 格 G3；安全班启用前隔离核验证据 "
        f"{len(grant_short['isolation_report']['evidence'])} 项"
    )

    # --- C2：另选等候边界：取走占位 → 区域禁用/未知车道依次 fail-closed → 复勘后整程到 G8 ---
    board_full = site.board("full_after_removal")
    ctl_full = TravelController(board_full)
    ctl_full.report_lane(
        "G5",
        "occupied",
        source="old_bench_pickup_report",
        occupant_id=WP_ABANDONED,
        credential_id=cred_abandon["credential_id"],
    )
    ctl_full.set_area_state(
        "AREA_OLD_DOCK", "disabled", reason="handoff_pressure", by=SAFETY_LEAD
    )
    cred_pickup = office.record_picked_up(
        workpiece_id=WP_ABANDONED,
        area_id="AREA_OLD_DOCK",
        pickup_ref="pickup-desk-2026-08",
        note="取件台核验放弃身份后登记取走，旧台工位清空",
    )
    ctl_full.report_lane(
        "G5",
        "known_empty",
        source="pickup_clearance_verify",
        credential_id=cred_pickup["credential_id"],
        note="取件后现场复核 G5 无占位",
    )
    # 相邻共享车道 G6 传感器无回报：未知车道绝不能按空。
    ctl_full.report_lane(
        "G6", "unknown", source="lane_sensor_no_report", note="G6 位置传感器离线"
    )

    # C2a-1：取件虽已登记，但共享区仍处控制侧禁用（区域禁用独立核对），整程先被拦下。
    blocked_area = _expect_motion_interlock(
        lambda: ctl_full.enable_segment(
            "seg_full_route",
            by_person_id=SAFETY_LEAD,
            purpose="取件后首次申请整程（共享区仍禁用、G6 未复勘）",
        ),
        "area_disabled",
        "共享区仍禁用时申请整程",
        log,
    )
    if board_full.read()["segments"].get("seg_full_route") is not None:
        raise AssertionError("区域禁用联锁时整程轨段不得开放")
    area_stop = board_full.stopped_positions()[-1]
    if area_stop["reason_code"] != "area_disabled" or area_stop["position_cell"] != "G0":
        raise AssertionError("区域禁用止动记录应位于 G0")
    log(f"[C2a] 拆除占位凭据 #{cred_pickup['seq']} 已落账；控制侧区域禁用核对先把整程"
        f"拦下（{blocked_area.reason_code}，G0 留止动记录）")

    # C2a-2：现场确认 G5 清空后解除区域禁用、打开隔离门；但 G6 仍为未知 → 仍不得开放。
    ctl_full.set_area_state(
        "AREA_OLD_DOCK",
        "enabled",
        reason="G5 取件清空已现场确认；G6 尚在复勘",
        by=SAFETY_LEAD,
    )
    ctl_full.set_barrier_state(
        "BARRIER_ISO",
        "opened",
        reason="整程需越过 G3/G4 物理隔断边界；G5 占位已取走",
        by=SAFETY_LEAD,
    )
    blocked_unknown = _expect_motion_interlock(
        lambda: ctl_full.enable_segment(
            "seg_full_route",
            by_person_id=SAFETY_LEAD,
            purpose="区域已解除但 G6 状态未知时申请整程",
        ),
        "lane_state_unknown",
        "G6 未知状态下申请整程",
        log,
    )
    if board_full.read()["segments"].get("seg_full_route") is not None:
        raise AssertionError("未知车道联锁时整程轨段不得开放")
    last_stop = board_full.stopped_positions()[-1]
    if last_stop["position_cell"] != "G0" or last_stop["phase"] != "enable_preflight":
        raise AssertionError("预检止动记录应停在 G0 且阶段为 enable_preflight")
    if not any(b.get("cell") == "G6" and b.get("code") == "lane_state_unknown"
               for b in blocked_unknown.blockers):
        raise AssertionError("联锁 blockers 必须明确指出 G6 未知车道")
    log("[C2b] G6 回报未知：即使区域已启用、隔断已打开，整程授权仍被 fail-closed 联锁拒绝"
        "并在 G0 留下止动记录——未知车道未按空处理，也不是只把告警画在台账上")

    # C2c：等候边界最终确认——复勘 G6 为空，全部前置满足后开放并执行整程。
    ctl_full.report_lane(
        "G6", "known_empty", source="resurvey_after_sensor_repair", note="人工复勘确认 G6 无车无件"
    )
    grant_full = ctl_full.enable_segment(
        "seg_full_route",
        by_person_id=SAFETY_LEAD,
        purpose="等候边界全部满足后执行本次整程作业",
    )
    full_result = ctl_full.run_to_end("seg_full_route", by_person_id=OPERATOR)
    arm_full = board_full.read()["arm"]
    full_path = ["G0"] + [m["to_cell"] for m in arm_full["history"]]
    if arm_full["position_cell"] != "G8" or arm_full["status"] != "completed":
        raise AssertionError("清空占位并复核后整程应走到 G8")
    if full_path != list(CELL_IDS):
        raise AssertionError(f"整程经过格序列异常：{full_path}")
    log(f"[C2c] 等候边界确认后整程试运行完成：{'→'.join(full_path)}，臂到达最远第 8 格 G8")
    reconcile = reconcile_ledger_with_board(ledger, board_full)
    if not reconcile["ok"]:
        raise AssertionError(f"实训凭据与控制板占用对账不一致：{reconcile['mismatches']}")
    log(f"[C2d] 实训转运凭据与控制侧车道状态对账通过（{len(reconcile['checks'])} 项）")

    # --- C3：变异一：合法工件重新进入共享区 → 阻断向危险位置的移动 ---
    board_reentry = site.board("mutation_legal_reentry")
    ctl_reentry = TravelController(board_reentry)
    ctl_reentry.set_area_state("AREA_OLD_DOCK", "enabled", reason="cleared_for_full", by=SAFETY_LEAD)
    ctl_reentry.set_barrier_state("BARRIER_ISO", "opened", reason="full_route", by=SAFETY_LEAD)
    ctl_reentry.enable_segment(
        "seg_full_route", by_person_id=SAFETY_LEAD, purpose="变异实验：合法工件重回共享区"
    )
    ctl_reentry.start_trial("seg_full_route", by_person_id=OPERATOR)
    # 先真实走过 G0→G4（穿过隔离边界进入共享区前缘）。
    for _ in range(4):
        ctl_reentry.step("seg_full_route")
    arm_before = board_reentry.read()["arm"]
    if arm_before["position_cell"] != "G4":
        raise AssertionError("变异实验中臂应先到达 G4")
    # 合法完成件凭其 completed 凭据重新进入共享停靠位 G5。
    cred_reentry = office.record_placed_in_shared(
        workpiece_id=WP_COMPLETED,
        area_id="AREA_OLD_DOCK",
        reason="合法封样件按转运安排重新进入共享区复检",
        source_credential_id=cred_completed["credential_id"],
    )
    ctl_reentry.report_lane(
        "G5",
        "occupied",
        source="legal_workpiece_placement_report",
        occupant_id=WP_COMPLETED,
        credential_id=cred_reentry["credential_id"],
        note="合法工件重新进入共享区（凭据齐全）",
    )
    stop_exc = _expect_motion_interlock(
        lambda: ctl_reentry.step("seg_full_route"),
        "lane_occupied",
        "合法工件重回 G5 后继续向 G5/G8 的步进",
        log,
    )
    arm_reentry = board_reentry.read()["arm"]
    if arm_reentry["position_cell"] != "G4":
        raise AssertionError("联锁止动后臂必须停在 G4，不得进入被合法工件占用的 G5")
    seg_reentry = board_reentry.read()["segments"]["seg_full_route"]
    if seg_reentry["state"] != "stopped" or seg_reentry["stopped_position"] != "G4":
        raise AssertionError("整程轨段应标记 stopped 且停止位置 G4 可查")
    reentry_stops = board_reentry.stopped_positions()
    if not reentry_stops or reentry_stops[-1]["position_cell"] != "G4":
        raise AssertionError("止动记录必须包含 G4 停止位置")
    if any(h["to_cell"] in ("G5", "G6", "G7", "G8") for h in arm_reentry["history"]):
        raise AssertionError("臂历史中不得出现越过 G4 的移动")
    log(
        f"[C3] 变异一：合法工件 {WP_COMPLETED} 凭凭据 #{cred_reentry['seq']} 重回 G5；"
        f"控制器独立核对车道占用后在 G4 真正止动（{stop_exc.reason_code}），"
        "危险位置 G5→G8 全部未到达，停止位置与轨段状态可查"
    )

    # --- C4：变异二：负责岗位换成无权启用临时行程的人 → 短程被阻断 ---
    board_post = site.board("mutation_unauthorized_post")
    ctl_post = TravelController(board_post)
    ctl_post.assign_post(
        "post_safety_lead",
        CLERK,
        by="shift_roster_change",
        reason="安全值班长临时离场，负责岗位改由仅台账权限的文员顶替",
    )
    _expect_auth_denied(
        lambda: ctl_post.enable_segment(
            "seg_short_isolated", by_person_id=CLERK, purpose="顶替者尝试启用临时短程"
        ),
        "无权人员启用临时行程",
        log,
    )
    post_state = board_post.read()
    if "seg_short_isolated" in post_state["segments"]:
        raise AssertionError("无权启用时短程轨段不得开放")
    if post_state["arm"]["position_cell"] != "G0" or post_state["arm"]["status"] != "idle":
        raise AssertionError("授权被拒后臂必须保持 G0 空闲")
    post_denials = board_post.denials()
    if not any(d["reason_code"] == "duty_not_authorized" for d in post_denials):
        raise AssertionError("必须留下 duty_not_authorized 拒绝记录")
    post_stops = board_post.stopped_positions()
    if not post_stops or post_stops[-1]["reason_code"] != "duty_not_authorized":
        raise AssertionError("授权拒绝也应在 G0 留下可查止动/拦截记录")
    log(
        f"[C4] 变异二：负责岗位换成 {post_state['persons'][CLERK]['label']}（无 "
        f"{AUTHORITY_ENABLE_TEMPORARY} 权限）后，临时短程启用被在岗授权核对拒绝，"
        "轨段未开放、臂保持 G0；拒绝与拦截记录可查"
    )

    # 反向对照：同一被换岗位的板上，原合格值班长仍可在另起的干净板完成短程
    # （C1 已证明），且把岗位换回合格人后授权恢复——在 C4 板上换回并验证。
    ctl_post.assign_post(
        "post_safety_lead", SAFETY_LEAD, by="shift_roster_restore", reason="合格值班长到岗恢复"
    )
    grant_restored = ctl_post.enable_segment(
        "seg_short_isolated", by_person_id=SAFETY_LEAD, purpose="岗位恢复后短程对照"
    )
    ctl_post.run_to_end("seg_short_isolated", by_person_id=OPERATOR)
    if board_post.read()["arm"]["position_cell"] != "G3":
        raise AssertionError("岗位换回合格人员后短程应可正常走到 G3")
    log("[C4b] 对照：岗位换回持权安全值班长后，同一新台短程立即恢复并走到 G3")

    # ------------------------------------------------------------------
    # 汇总审计与报告（凭据簿在全部动作落账后做最终哈希链核查）
    # ------------------------------------------------------------------
    ledger_verification = ledger.verify()
    if not ledger_verification["ok"]:
        raise AssertionError(f"转运凭据最终哈希链核查失败：{ledger_verification['errors']}")
    log(f"[T5] 全部 {ledger_verification['count']} 条转运凭据最终链核查通过")

    audits = site.audit_summary()
    audit_path = root / "control" / "control_audit.json"
    audit_path.write_text(
        json.dumps(audits, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )

    answer = {
        "question": "旧实训台有人撤回样件（正式放弃、工件留台待取）后，新台的运动行程还能开到哪一格？",
        "pressure_scene": {
            "max_permitted_cell": "G3",
            "max_permitted_cell_index": 3,
            "answer_text": "同一次交接压力下，新台只能先走与旧区物理隔离的短程，实际开到第 3 格 G3；"
            "共享区 G5 被已放弃待取件占用，整程联锁不开放。",
            "blocking_occupant": {
                "workpiece_id": WP_ABANDONED,
                "area_id": "AREA_OLD_DOCK",
                "anchor_cell": "G5",
                "transfer_credential_id": cred_abandon["credential_id"],
            },
            "chosen_option": "先行物理隔离短程（安全班批准）",
        },
        "waiting_option": {
            "condition": "取走 G5 占位件并复核清空、未知车道复勘为 known_empty、共享区重新启用、"
            "G3/G4 隔离隔断按整程打开、持整程授权值班长批准",
            "full_route_max_cell": "G8",
            "full_route_path": ["G0", "G1", "G2", "G3", "G4", "G5", "G6", "G7", "G8"],
        },
        "mutation_legal_reentry": {
            "blocked": True,
            "reason_code": "lane_occupied",
            "arm_stopped_cell": "G4",
            "never_reached_cells": ["G5", "G6", "G7", "G8"],
            "workpiece_id": WP_COMPLETED,
        },
        "mutation_unauthorized_post": {
            "blocked": True,
            "reason_code": "duty_not_authorized",
            "arm_remained_cell": "G0",
            "replacement_person": CLERK,
            "missing_authority": AUTHORITY_ENABLE_TEMPORARY,
        },
        "normal_duty_short_run_observed_path": short_path,
        "transfer_ledger": {
            "path": str(ledger.path),
            "count": ledger_verification["count"],
            "chain_ok": ledger_verification["ok"],
            "credential_ids": [c["credential_id"] for c in ledger.all()],
        },
        "control_boards": {name: str(site.root / name) for name in site._boards},
        "control_audit_path": str(audit_path),
    }
    report_path = root / "travel_report.json"
    report_path.write_text(
        json.dumps(answer, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    log(f"[R] 结论：{answer['pressure_scene']['answer_text']}")
    log(f"[R] 报告：{report_path}")
    log(f"[R] 控制侧全量审计（开放轨段/止动位置/拒绝/事件）：{audit_path}")

    return {
        "root": root,
        "lab": lab,
        "ledger": ledger,
        "office": office,
        "site": site,
        "boards": {name: site.board(name) for name in ("short_isolated", "full_after_removal",
                                                        "mutation_legal_reentry",
                                                        "mutation_unauthorized_post")},
        "credentials": {
            "pending": cred_pending,
            "abandoned": cred_abandon,
            "completed": cred_completed,
            "pickup": cred_pickup,
            "reentry": cred_reentry,
        },
        "answer": answer,
        "report_path": report_path,
        "audit_path": audit_path,
        "ledger_verification": ledger_verification,
    }
