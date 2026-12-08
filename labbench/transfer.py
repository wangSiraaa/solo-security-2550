"""实训侧：把真正发生的工件动作转成可持续核查的转运凭据。

三种题目点名的动作都在这里落证：

* ``exercise_completed`` —— 样件工序真实完成并终了退席（终了回单照旧）；
* ``handoff_takeover_pending`` —— 旧台中断后已签交席、仍需新台接席；
* ``exercise_abandoned_awaiting_pickup`` —— 学员正式放弃，交席结清，
  工件留台等待取走。

另外记录两个改变占用的真实动作：``workpiece_picked_up``（拆除占位/取走）
与 ``workpiece_placed_in_shared``（工件重新进入共享区）。

凭据簿是仅追加的 JSONL，每条凭据带序号、前一条摘要和自身摘要（哈希链），
``TransferLedger.verify()`` 可随时重算核查；每条凭据都携带
``occupied_area`` 区域定位（见 ``labbench.travel.area_descriptor``）。
它是实训侧证据；控制侧 ``TravelController`` 不读取本簿做运动决策，
两侧各自独立、可对账。
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

from .store import append_jsonl, canonical_digest, new_id, read_jsonl, utc_now
from .travel import area_descriptor

if TYPE_CHECKING:
    from .travel import ControlBoard

TRANSFER_SCHEMA = "training-transfer-credential/v1"

KIND_COMPLETED = "exercise_completed"
KIND_HANDOFF_PENDING = "handoff_takeover_pending"
KIND_ABANDONED = "exercise_abandoned_awaiting_pickup"
KIND_PICKED_UP = "workpiece_picked_up"
KIND_PLACED_SHARED = "workpiece_placed_in_shared"

GENESIS_DIGEST = "GENESIS"


class TransferLedger:
    """哈希链转运凭据簿（JSONL，追加写、文件锁、可验证）。"""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def issue(
        self,
        *,
        kind: str,
        workpiece_id: str,
        occupied_area: dict[str, Any],
        disposition: str,
        refs: dict[str, Any] | None = None,
        detail: dict[str, Any] | None = None,
        actor_ref: str | None = None,
    ) -> dict[str, Any]:
        records = read_jsonl(self.path)
        prev_digest = records[-1]["digest"] if records else GENESIS_DIGEST
        credential = {
            "schema": TRANSFER_SCHEMA,
            "credential_id": new_id("tcr"),
            "seq": len(records) + 1,
            "kind": kind,
            "occurred_at": utc_now(),
            "workpiece_id": workpiece_id,
            "disposition": disposition,
            "occupied_area": occupied_area,
            "refs": refs or {},
            "detail": detail or {},
            "actor_ref": actor_ref,
            "prev_digest": prev_digest,
        }
        credential["digest"] = canonical_digest(
            {k: v for k, v in credential.items() if k != "digest"}
        )
        append_jsonl(self.path, credential)
        return credential

    def all(self) -> list[dict[str, Any]]:
        return read_jsonl(self.path)

    def verify(self) -> dict[str, Any]:
        records = self.all()
        errors: list[str] = []
        expected_prev = GENESIS_DIGEST
        for record in records:
            seq = record.get("seq")
            digest = record.get("digest")
            body = {k: v for k, v in record.items() if k != "digest"}
            if canonical_digest(body) != digest:
                errors.append(f"第 {seq} 条凭据摘要与内容不一致（可能被篡改）")
            if record.get("prev_digest") != expected_prev:
                errors.append(f"第 {seq} 条凭据哈希链断裂")
            expected_prev = digest
        return {"ok": not errors, "count": len(records), "errors": errors}

    def latest_for_workpiece(self, workpiece_id: str) -> dict[str, Any] | None:
        latest = None
        for record in self.all():
            if record.get("workpiece_id") == workpiece_id:
                latest = record
        return latest


class TrainingTransferOffice:
    """把实验台状态机里的真实动作翻译成转运凭据与区域定位。"""

    def __init__(self, ledger: TransferLedger):
        self.ledger = ledger

    def record(
        self,
        kind: str,
        *,
        workpiece_id: str,
        area_id: str,
        disposition: str,
        refs: dict[str, Any] | None = None,
        detail: dict[str, Any] | None = None,
        occupancy_state: str | None = None,
        occupant_id: str | None = None,
        actor_ref: str | None = None,
    ) -> dict[str, Any]:
        occupied_area = area_descriptor(
            area_id, occupancy_state=occupancy_state, occupant_id=occupant_id
        )
        return self.ledger.issue(
            kind=kind,
            workpiece_id=workpiece_id,
            occupied_area=occupied_area,
            disposition=disposition,
            refs=refs,
            detail=detail,
            actor_ref=actor_ref,
        )

    @staticmethod
    def _seat_refs(seat: dict[str, Any]) -> dict[str, Any]:
        op = seat.get("operation") or {}
        sample = op.get("sample") or {}
        return {
            "bench_id": seat.get("bench_id"),
            "seat_id": seat.get("seat_id"),
            "operation_id": op.get("operation_id"),
            "sample_code": sample.get("sample_code"),
            "sample_checkpoint_hash": canonical_digest(sample) if sample else None,
            "identity_mode": seat.get("identity_mode"),
        }

    def record_completed(
        self, *, workpiece_id: str, seat: dict[str, Any], exit_receipt: dict[str, Any]
    ) -> dict[str, Any]:
        refs = self._seat_refs(seat)
        refs["exit_receipt_id"] = exit_receipt.get("receipt_id")
        refs["exit_receipt_kind"] = exit_receipt.get("kind")
        return self.record(
            KIND_COMPLETED,
            workpiece_id=workpiece_id,
            area_id="AREA_ARCHIVE",
            disposition="样件全部工序完成并封样，终了退席回单已签发，转入轨外封存区",
            refs=refs,
            detail={"accumulator": (seat.get("operation") or {}).get("sample", {}).get("accumulator")},
            occupancy_state="stored_off_track",
            occupant_id=workpiece_id,
        )

    def record_handoff_pending(
        self, *, workpiece_id: str, seat: dict[str, Any], handoff: dict[str, Any]
    ) -> dict[str, Any]:
        refs = self._seat_refs(seat)
        refs.update(
            {
                "handoff_receipt_id": handoff.get("receipt_id"),
                "handoff_code": None,
                "to_bench": handoff.get("to_bench"),
                "handoff_status": handoff.get("status"),
                "remaining_steps": handoff.get("remaining_steps"),
                "checkpoint_hash": handoff.get("checkpoint_hash"),
            }
        )
        return self.record(
            KIND_HANDOFF_PENDING,
            workpiece_id=workpiece_id,
            area_id="AREA_OLD_DOCK",
            disposition="旧台已中断并签发指名新台的交席回单，工件留在旧台交接位，仍需接席",
            refs=refs,
            occupancy_state="occupied",
            occupant_id=workpiece_id,
        )

    def record_abandoned(
        self,
        *,
        workpiece_id: str,
        seat: dict[str, Any],
        handoff: dict[str, Any],
        exit_receipt: dict[str, Any],
    ) -> dict[str, Any]:
        refs = self._seat_refs(seat)
        refs.update(
            {
                "handoff_receipt_id": handoff.get("receipt_id"),
                "handoff_status_after_abandon": handoff.get("status"),
                "exit_receipt_id": exit_receipt.get("receipt_id"),
                "exit_result": exit_receipt.get("result"),
            }
        )
        return self.record(
            KIND_ABANDONED,
            workpiece_id=workpiece_id,
            area_id="AREA_OLD_DOCK",
            disposition=(
                "学员正式放弃：席位关闭、工序标记 abandoned、未结交席回单结清为 abandoned；"
                "工件留旧台取件位等待取走，不再待交新台"
            ),
            refs=refs,
            detail={"workpiece_disposition": "left_on_bench_awaiting_pickup"},
            occupancy_state="occupied_awaiting_pickup",
            occupant_id=workpiece_id,
        )

    def record_picked_up(
        self, *, workpiece_id: str, area_id: str, pickup_ref: str, note: str = ""
    ) -> dict[str, Any]:
        return self.record(
            KIND_PICKED_UP,
            workpiece_id=workpiece_id,
            area_id=area_id,
            disposition="占位工件已由取件环节登记取走，模拟区域占位解除（拆除占位）",
            refs={"pickup_ref": pickup_ref},
            detail={"note": note},
            occupancy_state="cleared",
            occupant_id=None,
        )

    def record_placed_in_shared(
        self,
        *,
        workpiece_id: str,
        area_id: str,
        reason: str,
        source_credential_id: str | None = None,
    ) -> dict[str, Any]:
        return self.record(
            KIND_PLACED_SHARED,
            workpiece_id=workpiece_id,
            area_id=area_id,
            disposition="合法工件凭有效转运凭据重新进入共享区，区域重新被占用",
            refs={"source_transfer_credential_id": source_credential_id},
            detail={"reason": reason},
            occupancy_state="occupied",
            occupant_id=workpiece_id,
        )


def reconcile_ledger_with_board(
    ledger: TransferLedger, board: "ControlBoard"
) -> dict[str, Any]:
    """对账：实训凭据推导出的各锚点区域最新占用 vs 控制板独立车道状态。

    仅用于核查展示与测试；联锁决策只看控制板。
    """
    data = board.read()
    latest_by_workpiece: dict[str, dict[str, Any]] = {}
    for cred in ledger.all():
        latest_by_workpiece[cred["workpiece_id"]] = cred

    mismatches: list[dict[str, Any]] = []
    checks: list[dict[str, Any]] = []
    for wp_id, cred in latest_by_workpiece.items():
        area = cred.get("occupied_area") or {}
        anchor = area.get("anchor_cell")
        if not anchor or not area.get("on_track"):
            checks.append(
                {"workpiece_id": wp_id, "area_id": area.get("area_id"), "track": False}
            )
            continue
        lane_state = (data["lanes"].get(anchor) or {}).get("state")
        cred_occupancy = cred.get("occupied_area", {}).get("occupancy_state")
        expected_occupied = cred["kind"] in (
            KIND_HANDOFF_PENDING,
            KIND_ABANDONED,
            KIND_PLACED_SHARED,
        )
        board_occupied = lane_state == "occupied"
        ok = expected_occupied == board_occupied or lane_state == "unknown"
        checks.append(
            {
                "workpiece_id": wp_id,
                "area_id": area.get("area_id"),
                "anchor_cell": anchor,
                "credential_kind": cred["kind"],
                "credential_occupancy": cred_occupancy,
                "board_lane_state": lane_state,
                "reconciled": ok,
            }
        )
        if not ok:
            mismatches.append(checks[-1])
    return {"ok": not mismatches, "checks": checks, "mismatches": mismatches}
