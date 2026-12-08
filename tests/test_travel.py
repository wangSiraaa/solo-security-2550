from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from labbench.errors import AuthorizationDenied, MotionInterlock
from labbench.lab import Lab
from labbench.scenarios import issue_correct_bundle
from labbench.travel import (
    CELL_IDS,
    ControlBoard,
    TravelController,
)
from labbench.travel_scenario import WP_ABANDONED, run_travel_scenario
from labbench.transfer import TransferLedger

REPO_ROOT = Path(__file__).resolve().parent.parent


class ReleasedIssueCheckTests(unittest.TestCase):
    """仓中 known_issues/released.py 是题目指定的回归检查，必须可直接跑通。"""

    def test_released_script_passes_directly(self) -> None:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(REPO_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
        proc = subprocess.run(
            [sys.executable, str(REPO_ROOT / "known_issues" / "released.py")],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(
            proc.returncode,
            0,
            msg=f"released.py 失败：\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}",
        )
        self.assertIn("Control:", proc.stdout)

    def test_abandonment_settles_outstanding_handoff(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            lab = Lab.create(Path(folder) / "school", mode="holder")
            people = lab.seed_named_cast()
            ids = [people["a_card"]["card_id"], people["b_card"]["card_id"]]
            desk = lab.bench_a
            bundle = issue_correct_bundle(
                lab, people, ids, "bench_a", desk.create_challenge("open")
            )
            _, token = desk.open_seat(
                bundle,
                resolve_card=lab.resolve_card,
                verify_identity=lab.verify_identity,
                receipt_book=lab.receipt_book,
            )
            desk.start_operation(token)
            desk.operate_next(token)
            desk.interrupt_operation(token)
            code, handoff = desk.create_handoff_receipt(token, "bench_b")
            seat, _ = desk.exit_seat(token, lab.receipt_book, abandon_interrupted=True)

            self.assertEqual(seat["status"], "closed")
            self.assertEqual(seat["operation"]["status"], "abandoned")
            receipt = desk.read_state()["handoff_receipts"][handoff["receipt_id"]]
            self.assertEqual(receipt["status"], "abandoned")
            self.assertNotEqual(receipt["status"], "unsettled")
            # 结清后的回单不能再被接手。
            self.assertIsNone(
                lab.bench_b.consume_handoff_receipt(
                    code,
                    target_bench_id="bench_b",
                    expected_card_ids=ids,
                    new_seat_id="seat-after-abandon",
                )
            )
            # 重复退席幂等返回同一回单。
            _, again = desk.exit_seat(token, lab.receipt_book)
            self.assertEqual(again["receipt_id"], seat["exit_receipt"]["receipt_id"])


class TravelScenarioEndToEndTests(unittest.TestCase):
    def test_full_travel_scenario_all_claims_hold(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            result = run_travel_scenario(Path(td) / "travel", log=lambda _msg: None)
            answer = result["answer"]

            # 核心答案：压力下只能到 G3；清除占位并确认边界后整程到 G8。
            self.assertEqual(answer["pressure_scene"]["max_permitted_cell"], "G3")
            self.assertEqual(answer["pressure_scene"]["max_permitted_cell_index"], 3)
            self.assertEqual(answer["normal_duty_short_run_observed_path"],
                             ["G0", "G1", "G2", "G3"])
            self.assertEqual(answer["waiting_option"]["full_route_max_cell"], "G8")
            self.assertEqual(answer["waiting_option"]["full_route_path"], list(CELL_IDS))

            # 两类改变都真的阻断了危险位置移动。
            self.assertTrue(answer["mutation_legal_reentry"]["blocked"])
            self.assertEqual(answer["mutation_legal_reentry"]["arm_stopped_cell"], "G4")
            self.assertEqual(answer["mutation_unauthorized_post"]["reason_code"],
                             "duty_not_authorized")
            self.assertEqual(answer["mutation_unauthorized_post"]["arm_remained_cell"], "G0")

            # 转运凭据：三种动作齐备且哈希链可核查，最终 5 条。
            verification = result["ledger"].verify()
            self.assertTrue(verification["ok"], verification["errors"])
            self.assertEqual(verification["count"], 5)
            kinds = [c["kind"] for c in result["ledger"].all()]
            self.assertIn("handoff_takeover_pending", kinds)
            self.assertIn("exercise_abandoned_awaiting_pickup", kinds)
            self.assertIn("exercise_completed", kinds)
            self.assertIn("workpiece_picked_up", kinds)
            self.assertIn("workpiece_placed_in_shared", kinds)
            for cred in result["ledger"].all():
                self.assertIn("occupied_area", cred)
                self.assertTrue(cred["occupied_area"]["area_id"])

            # 产物文件存在且审计 JSON 可解析、可查询。
            self.assertTrue(result["report_path"].exists())
            self.assertTrue(result["audit_path"].exists())
            audit = json.loads(result["audit_path"].read_text(encoding="utf-8"))
            self.assertEqual(set(audit), {
                "short_isolated", "full_after_removal",
                "mutation_legal_reentry", "mutation_unauthorized_post",
            })
            short_board = result["boards"]["short_isolated"]
            self.assertEqual(short_board.read()["arm"]["position_cell"], "G3")
            self.assertTrue(
                any(s["segment_id"] == "seg_short_isolated" and s["state"] == "completed"
                    for s in short_board.opened_segments())
            )
            reentry = result["boards"]["mutation_legal_reentry"]
            self.assertEqual(reentry.read()["arm"]["position_cell"], "G4")
            self.assertEqual(reentry.stopped_positions()[-1]["reason_code"], "lane_occupied")
            post_board = result["boards"]["mutation_unauthorized_post"]
            codes = [d["reason_code"] for d in post_board.denials()]
            self.assertIn("duty_not_authorized", codes)
            # 换岗恢复后同一板短程仍可完成（对照）。
            self.assertEqual(post_board.read()["arm"]["position_cell"], "G3")

            # 报告里的链计数必须是最终值。
            report = json.loads(result["report_path"].read_text(encoding="utf-8"))
            self.assertEqual(report["transfer_ledger"]["count"], 5)
            self.assertTrue(report["transfer_ledger"]["chain_ok"])

    def test_cli_travel_command_returns_zero(self) -> None:
        from labbench.cli import main

        with tempfile.TemporaryDirectory() as td:
            rc = main(["travel", "--dir", str(Path(td) / "cli-travel")])
            self.assertEqual(rc, 0)
            self.assertTrue((Path(td) / "cli-travel" / "travel_report.json").exists())


class ControllerInterlockUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)

    def tearDown(self) -> None:
        self._td.cleanup()

    def _board(self, name: str = "b") -> ControlBoard:
        return ControlBoard(self.root / name)

    def test_normal_duty_traverses_approved_short_segment(self) -> None:
        board = self._board("ok")
        ctl = TravelController(board)
        grant = ctl.enable_segment(
            "seg_short_isolated", by_person_id="person_safety_lead", purpose="test"
        )
        self.assertTrue(grant["isolation_report"]["verified"])
        result = ctl.run_to_end("seg_short_isolated", by_person_id="person_operator")
        self.assertTrue(result["at_end"])
        state = board.read()
        self.assertEqual(state["arm"]["position_cell"], "G3")
        self.assertEqual(state["arm"]["status"], "completed")
        self.assertEqual(
            [m["to_cell"] for m in state["arm"]["history"]], ["G1", "G2", "G3"]
        )
        opened = board.opened_segments()
        self.assertEqual(len(opened), 1)
        self.assertEqual(opened[0]["state"], "completed")
        self.assertEqual(board.stopped_positions(), [])

    def test_midrun_occupancy_real_stop_at_boundary(self) -> None:
        board = self._board("occ")
        ctl = TravelController(board)
        ctl.set_barrier_state("BARRIER_ISO", "opened", reason="full", by="person_safety_lead")
        ctl.enable_segment("seg_full_route", by_person_id="person_safety_lead")
        ctl.start_trial("seg_full_route", by_person_id="person_operator")
        for _ in range(4):  # G0 -> G4
            ctl.step("seg_full_route")
        self.assertEqual(board.read()["arm"]["position_cell"], "G4")

        ctl.report_lane(
            "G5", "occupied", source="sensor", occupant_id="WP-legal",
            credential_id="tcr_x",
        )
        with self.assertRaises(MotionInterlock) as ctx:
            ctl.step("seg_full_route")
        self.assertEqual(ctx.exception.reason_code, "lane_occupied")

        state = board.read()
        self.assertEqual(state["arm"]["position_cell"], "G4")  # 真正止动在当前格
        self.assertEqual(state["arm"]["status"], "stopped")
        seg = state["segments"]["seg_full_route"]
        self.assertEqual(seg["state"], "stopped")
        self.assertEqual(seg["stopped_position"], "G4")
        stops = board.stopped_positions()
        self.assertEqual(len(stops), 1)
        self.assertEqual(stops[0]["position_cell"], "G4")
        self.assertEqual(stops[0]["reason_code"], "lane_occupied")
        self.assertNotIn("G5", [m["to_cell"] for m in state["arm"]["history"]])
        # 事件流可查。
        kinds = [e["kind"] for e in board.events()]
        self.assertIn("arm_stopped_by_interlock", kinds)

    def test_unknown_lane_never_treated_empty(self) -> None:
        board = self._board("unk")
        ctl = TravelController(board)
        ctl.report_lane("G6", "unknown", source="sensor_offline")
        with self.assertRaises(MotionInterlock) as ctx:
            ctl.enable_segment("seg_full_route", by_person_id="person_safety_lead")
        self.assertEqual(ctx.exception.reason_code, "lane_state_unknown")
        self.assertIsNone(board.read()["segments"].get("seg_full_route"))
        stop = board.stopped_positions()[-1]
        self.assertEqual(stop["position_cell"], "G0")

        # 布局外的“未知车道”同样按未知处理。
        data = board.read()
        blockers = ctl._preflight_blockers(
            data, {"segment_id": "x", "cells": ["G0", "G9"], "enable_authority": "x"}
        )
        self.assertTrue(any(b["code"] == "lane_state_unknown" and b.get("cell") == "G9"
                            for b in blockers))

        # 车道记录缺失也按未知。
        del data["lanes"]["G6"]
        blockers = ctl._preflight_blockers(
            data, {"segment_id": "x", "cells": ["G6"], "enable_authority": "x"}
        )
        self.assertTrue(any(b["code"] == "lane_state_unknown" for b in blockers))

    def test_area_disabled_blocks_segment(self) -> None:
        board = self._board("area")
        ctl = TravelController(board)
        ctl.set_area_state(
            "AREA_SHORT_BAY", "disabled", reason="maintenance", by="person_safety_lead"
        )
        with self.assertRaises(MotionInterlock) as ctx:
            ctl.enable_segment("seg_short_isolated", by_person_id="person_safety_lead")
        self.assertEqual(ctx.exception.reason_code, "area_disabled")
        self.assertIsNone(board.read()["segments"].get("seg_short_isolated"))

    def test_full_route_requires_barrier_opened(self) -> None:
        board = self._board("barrier")
        ctl = TravelController(board)
        # 默认隔断 present_locked：整程要跨越 G3/G4，必须先打开。
        with self.assertRaises(MotionInterlock) as ctx:
            ctl.enable_segment("seg_full_route", by_person_id="person_safety_lead")
        self.assertEqual(ctx.exception.reason_code, "isolation_barrier_closed")
        ctl.set_barrier_state("BARRIER_ISO", "opened", reason="cleared", by="person_safety_lead")
        grant = ctl.enable_segment("seg_full_route", by_person_id="person_safety_lead")
        self.assertEqual(grant["state"], "opened")

    def test_short_segment_requires_locked_isolation_barrier(self) -> None:
        board = self._board("iso")
        ctl = TravelController(board)
        ctl.set_barrier_state(
            "BARRIER_ISO", "opened", reason="wrongly_open", by="person_safety_lead"
        )
        with self.assertRaises(MotionInterlock) as ctx:
            ctl.enable_segment("seg_short_isolated", by_person_id="person_safety_lead")
        self.assertEqual(ctx.exception.reason_code, "physical_isolation_not_verified")

    def test_post_swap_to_unauthorized_person_blocks_enable(self) -> None:
        board = self._board("post")
        ctl = TravelController(board)
        ctl.assign_post("post_safety_lead", "person_clerk", by="shift", reason="swap")
        with self.assertRaises(AuthorizationDenied) as ctx:
            ctl.enable_segment(
                "seg_short_isolated", by_person_id="person_clerk", purpose="try"
            )
        self.assertIn("duty_not_authorized", str(ctx.exception))
        state = board.read()
        self.assertNotIn("seg_short_isolated", state["segments"])
        self.assertEqual(state["arm"]["position_cell"], "G0")
        self.assertEqual(board.stopped_positions()[-1]["reason_code"], "duty_not_authorized")
        self.assertTrue(any(d["reason_code"] == "duty_not_authorized" for d in board.denials()))

    def test_unauthorized_operator_cannot_start_trial(self) -> None:
        board = self._board("op")
        ctl = TravelController(board)
        ctl.enable_segment("seg_short_isolated", by_person_id="person_safety_lead")
        ctl.assign_post("post_duty_operator", "person_clerk", by="shift", reason="swap")
        with self.assertRaises(AuthorizationDenied):
            ctl.start_trial("seg_short_isolated", by_person_id="person_clerk")
        self.assertEqual(board.read()["segments"]["seg_short_isolated"]["state"], "opened")
        self.assertEqual(board.read()["arm"]["status"], "idle")

    def test_off_duty_person_denied(self) -> None:
        board = self._board("off")
        ctl = TravelController(board)
        board.store.update(lambda d: d["persons"]["person_safety_lead"].__setitem__("on_duty", False))
        with self.assertRaises(AuthorizationDenied):
            ctl.enable_segment("seg_short_isolated", by_person_id="person_safety_lead")
        self.assertEqual(board.stopped_positions()[-1]["reason_code"], "duty_off_duty")


class TransferLedgerTests(unittest.TestCase):
    def test_hash_chain_verifies_and_detects_tampering(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "creds.jsonl"
            ledger = TransferLedger(path)
            area = {"area_id": "AREA_OLD_DOCK", "anchor_cell": "G5", "on_track": True,
                    "cells": ["G4", "G5", "G6"], "zone_id": "ZONE_OLD_SHARED",
                    "label": "x", "occupancy_state": "occupied", "occupant_id": "WP"}
            c1 = ledger.issue(kind="exercise_completed", workpiece_id="W1",
                              occupied_area=area, disposition="d")
            c2 = ledger.issue(kind="exercise_abandoned_awaiting_pickup", workpiece_id="W2",
                              occupied_area=area, disposition="d")
            self.assertTrue(ledger.verify()["ok"])
            self.assertEqual(c2["prev_digest"], c1["digest"])

            # 篡改第二条内容：摘要核查必须失败。
            lines = path.read_text(encoding="utf-8").splitlines()
            tampered = json.loads(lines[1])
            tampered["disposition"] = "tampered"
            lines[1] = json.dumps(tampered, ensure_ascii=False, sort_keys=True)
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            result = ledger.verify()
            self.assertFalse(result["ok"])
            self.assertTrue(result["errors"])


if __name__ == "__main__":
    unittest.main()
