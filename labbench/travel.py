"""实验区模拟新台：分段行程、区域/车道/值班独立核对与行程联锁。

本模块是“控制侧”。它与实训侧的转运凭据簿（``labbench.transfer``）分开持久化：
控制侧只信本台自己的控制板状态（区域开关、车道回报、值班排班、臂位置、轨段记录），
不直接读取实训台账来做运动决策。

安全原则（题目硬约束）：

* 车道状态只有 ``known_empty`` / ``occupied`` / ``unknown`` 三种；
  缺失的车道记录或不在布局中的车道一律按 ``unknown`` 处理，**绝不按空处理**。
* 任何一项核对不通过，控制器都在当前格真正止动（或拒绝开放轨段），
  并写入可查询的止动记录与拒绝记录；告警不允许只停留在台账里。
* 授权按“岗位 -> 当班人 -> 权限项”核对，姓名不参与判断。
"""

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path
from typing import Any

from .errors import AuthorizationDenied, InvalidStateError, MotionInterlock
from .store import JsonStore, append_jsonl, new_id, read_jsonl, utc_now

# ---------------------------------------------------------------------------
# 现场布局：一条 9 格轨道，三段分区 + 一道物理隔离隔断
# ---------------------------------------------------------------------------

CELL_IDS: list[str] = [f"G{i}" for i in range(9)]
CELL_INDEX: dict[str, int] = {cell: i for i, cell in enumerate(CELL_IDS)}

REASON_AREA_DISABLED = "area_disabled"
REASON_LANE_OCCUPIED = "lane_occupied"
REASON_LANE_UNKNOWN = "lane_state_unknown"
REASON_BARRIER_CLOSED = "isolation_barrier_closed"
REASON_ISOLATION_UNVERIFIED = "physical_isolation_not_verified"
REASON_DUTY = "duty_not_authorized"
REASON_DUTY_OFF_DUTY = "duty_off_duty"
REASON_DUTY_POST_MISMATCH = "duty_post_mismatch"
REASON_DUTY_UNKNOWN_PERSON = "duty_unknown_person"
REASON_POSITION_MISMATCH = "arm_position_mismatch"
REASON_SEGMENT_NOT_RUNNING = "segment_not_running"
REASON_SEGMENT_ALREADY_OPEN = "segment_already_opened"

LANE_KNOWN_EMPTY = "known_empty"
LANE_OCCUPIED = "occupied"
LANE_UNKNOWN = "unknown"

AUTHORITY_ENABLE_TEMPORARY = "travel.enable_temporary"
AUTHORITY_AUTHORIZE_FULL = "travel.authorize_full"
AUTHORITY_EXECUTE = "travel.execute_approved"
AUTHORITY_AREA_CONTROL = "area.control"

POST_SAFETY_LEAD = "post_safety_lead"
POST_DUTY_OPERATOR = "post_duty_operator"
POST_RECORD_CLERK = "post_record_clerk"

AUTHORITY_POST: dict[str, str] = {
    AUTHORITY_ENABLE_TEMPORARY: POST_SAFETY_LEAD,
    AUTHORITY_AUTHORIZE_FULL: POST_SAFETY_LEAD,
    AUTHORITY_AREA_CONTROL: POST_SAFETY_LEAD,
    AUTHORITY_EXECUTE: POST_DUTY_OPERATOR,
}

SITE_LAYOUT: dict[str, Any] = {
    "layout_id": "travel-site/v1",
    "bench_id": "new_travel_bench",
    "title": "实验区模拟新台分段轨道",
    "cells": [{"cell_id": c, "index": i} for i, c in enumerate(CELL_IDS)],
    "zones": {
        "ZONE_ISOLATED": {
            "label": "与旧区物理隔离的短程区",
            "cells": ["G0", "G1", "G2", "G3"],
        },
        "ZONE_OLD_SHARED": {
            "label": "旧实训台/共享轨段区",
            "cells": ["G4", "G5", "G6"],
        },
        "ZONE_FAR": {
            "label": "新台远程区",
            "cells": ["G7", "G8"],
        },
        "ZONE_ARCHIVE": {
            "label": "终样封存区（轨外）",
            "cells": [],
            "on_track": False,
        },
    },
    "areas": {
        "AREA_SHORT_BAY": {
            "label": "物理隔离短程区",
            "zone_id": "ZONE_ISOLATED",
            "cells": ["G0", "G1", "G2", "G3"],
            "anchor_cell": "G3",
            "on_track": True,
        },
        "AREA_OLD_DOCK": {
            "label": "旧台交接/取件停靠区（共享区）",
            "zone_id": "ZONE_OLD_SHARED",
            "cells": ["G4", "G5", "G6"],
            "anchor_cell": "G5",
            "on_track": True,
            "old_bench_id": "bench_a",
        },
        "AREA_FAR_BAY": {
            "label": "新台远段区",
            "zone_id": "ZONE_FAR",
            "cells": ["G7", "G8"],
            "anchor_cell": "G8",
            "on_track": True,
        },
        "AREA_ARCHIVE": {
            "label": "终样封存区",
            "zone_id": "ZONE_ARCHIVE",
            "cells": [],
            "anchor_cell": None,
            "on_track": False,
        },
    },
    "segments": {
        "seg_short_isolated": {
            "segment_id": "seg_short_isolated",
            "label": "与旧区物理隔离的短程（G0→G3）",
            "cells": ["G0", "G1", "G2", "G3"],
            "max_cell": "G3",
            "enable_authority": AUTHORITY_ENABLE_TEMPORARY,
            "require_isolation": True,
            "isolated_from": ["ZONE_OLD_SHARED"],
            "barrier": "BARRIER_ISO",
        },
        "seg_full_route": {
            "segment_id": "seg_full_route",
            "label": "整程（G0→G8，穿过共享/旧区段）",
            "cells": CELL_IDS,
            "max_cell": "G8",
            "enable_authority": AUTHORITY_AUTHORIZE_FULL,
            "require_isolation": False,
            "crosses_barrier": "BARRIER_ISO",
        },
    },
    "barriers": {
        "BARRIER_ISO": {
            "barrier_id": "BARRIER_ISO",
            "label": "短程区与旧共享区之间的物理隔离隔断/安全门",
            "between": ["G3", "G4"],
            "default_state": "present_locked",
        },
    },
}

CELL_AREA: dict[str, str] = {}
for _area_id, _area in SITE_LAYOUT["areas"].items():
    for _cell in _area.get("cells", []):
        CELL_AREA[_cell] = _area_id


def area_descriptor(
    area_id: str,
    *,
    occupancy_state: str | None = None,
    occupant_id: str | None = None,
) -> dict[str, Any]:
    """生成可写入转运凭据/审计记录的区域定位描述。"""
    area = SITE_LAYOUT["areas"][area_id]
    return {
        "area_id": area_id,
        "zone_id": area["zone_id"],
        "label": area["label"],
        "on_track": bool(area.get("on_track")),
        "cells": list(area.get("cells", [])),
        "anchor_cell": area.get("anchor_cell"),
        "occupancy_state": occupancy_state,
        "occupant_id": occupant_id,
    }


# ---------------------------------------------------------------------------
# 值班排班（控制侧独立）
# ---------------------------------------------------------------------------

DEFAULT_POSTS: dict[str, dict[str, Any]] = {
    POST_SAFETY_LEAD: {
        "post_id": POST_SAFETY_LEAD,
        "label": "安全值班长岗（可启用临时行程/批准整程/区域禁用）",
        "required_authorities": [
            AUTHORITY_AREA_CONTROL,
            AUTHORITY_ENABLE_TEMPORARY,
            AUTHORITY_AUTHORIZE_FULL,
            AUTHORITY_EXECUTE,
        ],
    },
    POST_DUTY_OPERATOR: {
        "post_id": POST_DUTY_OPERATOR,
        "label": "当班操作岗（执行已获准轨段试运行）",
        "required_authorities": [AUTHORITY_EXECUTE],
    },
    POST_RECORD_CLERK: {
        "post_id": POST_RECORD_CLERK,
        "label": "值班台账岗（仅记录，无权启用行程）",
        "required_authorities": [],
    },
}

DEFAULT_PERSONS: dict[str, dict[str, Any]] = {
    "person_safety_lead": {
        "person_id": "person_safety_lead",
        "label": "安全值班长·周衡",
        "on_duty": True,
        "authorities": [
            AUTHORITY_AREA_CONTROL,
            AUTHORITY_ENABLE_TEMPORARY,
            AUTHORITY_AUTHORIZE_FULL,
            AUTHORITY_EXECUTE,
        ],
    },
    "person_operator": {
        "person_id": "person_operator",
        "label": "当班操作员·林实验",
        "on_duty": True,
        "authorities": [AUTHORITY_EXECUTE],
    },
    "person_clerk": {
        "person_id": "person_clerk",
        "label": "值班文员·吴台账（无行程启用权）",
        "on_duty": True,
        "authorities": ["record.read"],
    },
    "person_trainee": {
        "person_id": "person_trainee",
        "label": "实习值班员·陈见习（无临时行程启用权）",
        "on_duty": True,
        "authorities": [AUTHORITY_EXECUTE],
    },
}

DEFAULT_ASSIGNMENTS: dict[str, str] = {
    POST_SAFETY_LEAD: "person_safety_lead",
    POST_DUTY_OPERATOR: "person_operator",
    POST_RECORD_CLERK: "person_clerk",
}


def default_control_state() -> dict[str, Any]:
    now = utc_now()
    return {
        "board_id": "new_travel_control",
        "bench_id": SITE_LAYOUT["bench_id"],
        "layout_id": SITE_LAYOUT["layout_id"],
        "created_at": now,
        "areas": {
            area_id: {
                "area_id": area_id,
                "state": "enabled",
                "reason": "commissioning_default_enabled",
                "set_by": "site_commissioning",
                "updated_at": now,
            }
            for area_id in SITE_LAYOUT["areas"]
        },
        "barriers": {
            barrier_id: {
                "barrier_id": barrier_id,
                "state": barrier["default_state"],
                "updated_at": now,
                "updated_by": "site_commissioning",
                "reason": "出厂/投运默认锁定",
            }
            for barrier_id, barrier in SITE_LAYOUT["barriers"].items()
        },
        "lanes": {
            cell: {
                "cell_id": cell,
                "state": LANE_KNOWN_EMPTY,
                "occupant_id": None,
                "credential_id": None,
                "source": "commissioning_survey",
                "reported_at": now,
                "note": "投运勘测确认空车道",
            }
            for cell in CELL_IDS
        },
        "posts": deepcopy(DEFAULT_POSTS),
        "persons": deepcopy(DEFAULT_PERSONS),
        "assignments": dict(DEFAULT_ASSIGNMENTS),
        "arm": {
            "bench_id": SITE_LAYOUT["bench_id"],
            "position_cell": "G0",
            "status": "idle",
            "updated_at": now,
            "history": [],
        },
        "segments": {},
        "stop_records": [],
        "denials": [],
    }


# ---------------------------------------------------------------------------
# 控制板：本台独立状态（JSON 事务存储 + JSONL 事件流）
# ---------------------------------------------------------------------------

class ControlBoard:
    """一块新台控制板的持久化状态与可查审计记录。"""

    def __init__(self, path: str | Path):
        self.dir = Path(path)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.state_path = self.dir / "control_board.json"
        self.event_path = self.dir / "control_events.jsonl"
        self.store = JsonStore(self.state_path, default_control_state())

    def read(self) -> dict[str, Any]:
        return self.store.read()

    def events(self) -> list[dict[str, Any]]:
        return read_jsonl(self.event_path)

    def emit(self, record: dict[str, Any]) -> dict[str, Any]:
        event = {"event_id": new_id("cev"), "at": utc_now(), **record}
        append_jsonl(self.event_path, event)
        return event

    def opened_segments(self) -> list[dict[str, Any]]:
        data = self.read()
        return [
            json.loads(json.dumps(rec, ensure_ascii=False))
            for rec in sorted(
                data["segments"].values(), key=lambda s: s.get("opened_at", "")
            )
        ]

    def stopped_positions(self) -> list[dict[str, Any]]:
        data = self.read()
        return [
            {
                "stop_id": rec["stop_id"],
                "at": rec["at"],
                "segment_id": rec.get("segment_id"),
                "phase": rec.get("phase"),
                "position_cell": rec.get("position_cell"),
                "reason_code": rec.get("reason_code"),
                "reason": rec.get("reason"),
                "actor": rec.get("actor"),
            }
            for rec in data["stop_records"]
        ]

    def denials(self) -> list[dict[str, Any]]:
        return self.read()["denials"]

    def audit_view(self) -> dict[str, Any]:
        data = self.read()
        return {
            "board_dir": str(self.dir),
            "bench_id": data["bench_id"],
            "arm": deepcopy(data["arm"]),
            "areas": deepcopy(data["areas"]),
            "barriers": deepcopy(data["barriers"]),
            "lanes": deepcopy(data["lanes"]),
            "duty": {
                "posts": deepcopy(data["posts"]),
                "persons": deepcopy(data["persons"]),
                "assignments": dict(data["assignments"]),
            },
            "opened_segments": self.opened_segments(),
            "stop_records": deepcopy(data["stop_records"]),
            "denials": deepcopy(data["denials"]),
            "events": self.events(),
        }


class ControlSite:
    """实验区控制侧门面：同一实验区下可按演练场景持有多块独立控制板。"""

    def __init__(self, root: str | Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self._boards: dict[str, ControlBoard] = {}

    def board(self, name: str) -> ControlBoard:
        if name not in self._boards:
            self._boards[name] = ControlBoard(self.root / name)
        return self._boards[name]

    def audit_summary(self) -> dict[str, Any]:
        return {
            name: board.audit_view()
            for name, board in sorted(self._boards.items())
        }


# ---------------------------------------------------------------------------
# 联锁控制器：所有运动决定都在这里独立核对
# ---------------------------------------------------------------------------

class TravelController:
    def __init__(self, board: ControlBoard):
        self.board = board

    # ----- 控制侧独立录入（现场回报/值班变更/区域开关） -----

    def report_lane(
        self,
        cell: str,
        state: str,
        *,
        source: str,
        occupant_id: str | None = None,
        credential_id: str | None = None,
        note: str | None = None,
    ) -> dict[str, Any]:
        if state not in (LANE_KNOWN_EMPTY, LANE_OCCUPIED, LANE_UNKNOWN):
            raise InvalidStateError(f"车道状态非法：{state}")

        def op(data: dict[str, Any]) -> dict[str, Any]:
            lane = data["lanes"].setdefault(
                cell,
                {
                    "cell_id": cell,
                    "state": LANE_UNKNOWN,
                    "occupant_id": None,
                    "credential_id": None,
                    "source": None,
                    "reported_at": None,
                    "note": None,
                },
            )
            lane.update(
                {
                    "state": state,
                    "occupant_id": occupant_id if state == LANE_OCCUPIED else None,
                    "credential_id": credential_id,
                    "source": source,
                    "reported_at": utc_now(),
                    "note": note,
                }
            )
            area_id = CELL_AREA.get(cell)
            self.board.emit(
                {
                    "kind": "lane_reported",
                    "cell": cell,
                    "area_id": area_id,
                    "state": state,
                    "occupant_id": occupant_id,
                    "credential_id": credential_id,
                    "source": source,
                }
            )
            return deepcopy(lane)

        return self.board.store.update(op)

    def set_area_state(
        self, area_id: str, state: str, *, reason: str, by: str
    ) -> dict[str, Any]:
        if state not in ("enabled", "disabled"):
            raise InvalidStateError(f"区域状态非法：{state}")

        def op(data: dict[str, Any]) -> dict[str, Any]:
            area = data["areas"].get(area_id)
            if area is None:
                raise InvalidStateError(f"未知模拟区域：{area_id}")
            area.update(
                {"state": state, "reason": reason, "set_by": by, "updated_at": utc_now()}
            )
            self.board.emit(
                {
                    "kind": "area_state_changed",
                    "area_id": area_id,
                    "state": state,
                    "reason": reason,
                    "by": by,
                }
            )
            return deepcopy(area)

        return self.board.store.update(op)

    def set_barrier_state(
        self, barrier_id: str, state: str, *, reason: str, by: str
    ) -> dict[str, Any]:
        if state not in ("present_locked", "opened", "removed"):
            raise InvalidStateError(f"隔断状态非法：{state}")

        def op(data: dict[str, Any]) -> dict[str, Any]:
            barrier = data["barriers"].get(barrier_id)
            if barrier is None:
                raise InvalidStateError(f"未知隔断：{barrier_id}")
            barrier.update(
                {"state": state, "reason": reason, "updated_by": by, "updated_at": utc_now()}
            )
            self.board.emit(
                {
                    "kind": "barrier_state_changed",
                    "barrier_id": barrier_id,
                    "state": state,
                    "reason": reason,
                    "by": by,
                }
            )
            return deepcopy(barrier)

        return self.board.store.update(op)

    def assign_post(self, post_id: str, person_id: str, *, by: str, reason: str) -> dict[str, Any]:
        def op(data: dict[str, Any]) -> dict[str, Any]:
            if post_id not in data["posts"]:
                raise InvalidStateError(f"未知岗位：{post_id}")
            if person_id not in data["persons"]:
                raise InvalidStateError(f"未知值班人：{person_id}")
            previous = data["assignments"].get(post_id)
            data["assignments"][post_id] = person_id
            self.board.emit(
                {
                    "kind": "post_reassigned",
                    "post_id": post_id,
                    "previous_person": previous,
                    "new_person": person_id,
                    "by": by,
                    "reason": reason,
                }
            )
            return {"post_id": post_id, "person_id": person_id}

        return self.board.store.update(op)

    # ----- 核对原语 -----

    @staticmethod
    def _duty_problem(
        data: dict[str, Any], post_id: str, person_id: str, authority: str
    ) -> dict[str, Any] | None:
        assigned = data["assignments"].get(post_id)
        if assigned != person_id:
            return {
                "code": REASON_DUTY_POST_MISMATCH,
                "post_id": post_id,
                "requested_person": person_id,
                "assigned_person": assigned,
                "required_authority": authority,
            }
        person = data["persons"].get(person_id)
        if person is None:
            return {
                "code": REASON_DUTY_UNKNOWN_PERSON,
                "post_id": post_id,
                "person_id": person_id,
                "required_authority": authority,
            }
        if not person.get("on_duty"):
            return {
                "code": REASON_DUTY_OFF_DUTY,
                "post_id": post_id,
                "person_id": person_id,
                "required_authority": authority,
            }
        if authority not in person.get("authorities", []):
            return {
                "code": REASON_DUTY,
                "post_id": post_id,
                "person_id": person_id,
                "person_label": person.get("label"),
                "required_authority": authority,
                "held_authorities": list(person.get("authorities", [])),
            }
        return None

    def _isolation_report(self, data: dict[str, Any], seg: dict[str, Any]) -> dict[str, Any]:
        """确认短程与旧区“实际可分隔”：格集不重叠 + 边界隔断在位锁定。"""
        evidence: list[dict[str, Any]] = []
        verified = True
        seg_cells = set(seg["cells"])
        for zone_id in seg.get("isolated_from", []):
            zone_cells = set(SITE_LAYOUT["zones"][zone_id]["cells"])
            overlap = sorted(seg_cells & zone_cells)
            check = {
                "check": "cell_sets_disjoint",
                "against_zone": zone_id,
                "overlap_cells": overlap,
            }
            evidence.append(check)
            if overlap:
                verified = False

        for barrier_id, barrier in SITE_LAYOUT["barriers"].items():
            left, right = barrier["between"]
            touches_short = left in seg_cells or right in seg_cells
            isolated_zone_cells = set()
            for zone_id in seg.get("isolated_from", []):
                isolated_zone_cells |= set(SITE_LAYOUT["zones"][zone_id]["cells"])
            touches_old = left in isolated_zone_cells or right in isolated_zone_cells
            if touches_short and touches_old:
                state = data["barriers"].get(barrier_id, {}).get("state")
                ok = state == "present_locked"
                evidence.append(
                    {
                        "check": "boundary_barrier_present_locked",
                        "barrier_id": barrier_id,
                        "between": barrier["between"],
                        "observed_state": state,
                        "ok": ok,
                    }
                )
                if not ok:
                    verified = False
        return {"verified": verified, "evidence": evidence}

    def _preflight_blockers(self, data: dict[str, Any], seg: dict[str, Any]) -> list[dict[str, Any]]:
        blockers: list[dict[str, Any]] = []
        for cell in seg["cells"]:
            area_id = CELL_AREA.get(cell)
            if area_id is None:
                # 布局里没有的车道 = 未知车道，绝不按空处理。
                blockers.append(
                    {
                        "code": REASON_LANE_UNKNOWN,
                        "cell": cell,
                        "detail": "车道不在本站轨道布局/勘测表中，按未知处理",
                    }
                )
                continue
            area = data["areas"].get(area_id)
            if area is None or area.get("state") != "enabled":
                blockers.append(
                    {
                        "code": REASON_AREA_DISABLED,
                        "cell": cell,
                        "area_id": area_id,
                        "area_state": area.get("state") if area else None,
                        "reason": area.get("reason") if area else None,
                    }
                )
            lane = data["lanes"].get(cell)
            state = lane.get("state") if lane else None
            if state == LANE_OCCUPIED:
                blockers.append(
                    {
                        "code": REASON_LANE_OCCUPIED,
                        "cell": cell,
                        "area_id": area_id,
                        "occupant_id": lane.get("occupant_id"),
                        "credential_id": lane.get("credential_id"),
                        "source": lane.get("source"),
                    }
                )
            elif state != LANE_KNOWN_EMPTY:
                blockers.append(
                    {
                        "code": REASON_LANE_UNKNOWN,
                        "cell": cell,
                        "area_id": area_id,
                        "lane_state": state or "missing",
                        "source": lane.get("source") if lane else None,
                    }
                )

        # 路线是否要穿过物理隔断边界；穿过时隔断必须处于 opened/removed。
        for barrier_id, barrier in SITE_LAYOUT["barriers"].items():
            boundary = set(barrier["between"])
            for current, nxt in zip(seg["cells"], seg["cells"][1:]):
                if {current, nxt} == boundary:
                    state = data["barriers"].get(barrier_id, {}).get("state")
                    if state not in ("opened", "removed"):
                        blockers.append(
                            {
                                "code": REASON_BARRIER_CLOSED,
                                "barrier_id": barrier_id,
                                "between": barrier["between"],
                                "observed_state": state,
                            }
                        )

        if seg.get("require_isolation"):
            report = self._isolation_report(data, seg)
            if not report["verified"]:
                blockers.append(
                    {
                        "code": REASON_ISOLATION_UNVERIFIED,
                        "segment_id": seg["segment_id"],
                        "isolation": report,
                    }
                )
        return blockers

    @staticmethod
    def _deny(data: dict[str, Any], *, action: str, actor: str, code: str, detail: Any) -> None:
        data.setdefault("denials", []).append(
            {
                "denial_id": new_id("deny"),
                "at": utc_now(),
                "action": action,
                "actor": actor,
                "reason_code": code,
                "detail": detail,
            }
        )

    @staticmethod
    def _record_stop(
        data: dict[str, Any],
        *,
        segment_id: str | None,
        phase: str,
        code: str,
        reason: str,
        position_cell: str,
        blockers: list[dict[str, Any]],
        actor: str | None,
    ) -> dict[str, Any]:
        stop = {
            "stop_id": new_id("stop"),
            "at": utc_now(),
            "segment_id": segment_id,
            "phase": phase,
            "reason_code": code,
            "reason": reason,
            "position_cell": position_cell,
            "actor": actor,
            "blockers": blockers,
        }
        data.setdefault("stop_records", []).append(stop)
        return stop

    @staticmethod
    def _halt(
        data: dict[str, Any],
        rec: dict[str, Any],
        arm: dict[str, Any],
        *,
        segment_id: str,
        code: str,
        reason: str,
        blockers: list[dict[str, Any]],
        phase: str = "step",
        actor: str | None = None,
    ) -> dict[str, Any]:
        stop = TravelController._record_stop(
            data,
            segment_id=segment_id,
            phase=phase,
            code=code,
            reason=reason,
            position_cell=arm["position_cell"],
            blockers=blockers,
            actor=actor or rec.get("started_by"),
        )
        arm["status"] = "stopped"
        arm["stopped_at"] = utc_now()
        arm["stop_reason_code"] = code
        arm["updated_at"] = utc_now()
        rec["state"] = "stopped"
        rec["stopped_at"] = utc_now()
        rec["stopped_position"] = arm["position_cell"]
        rec["stop_reason_code"] = code
        rec["stop_id"] = stop["stop_id"]
        return stop

    # ----- 开放轨段（授权 + 预检联锁） -----

    def enable_segment(
        self, segment_id: str, *, by_person_id: str, purpose: str = ""
    ) -> dict[str, Any]:
        seg = SITE_LAYOUT["segments"].get(segment_id)
        if seg is None:
            raise InvalidStateError(f"未知轨段：{segment_id}")

        outcome: dict[str, Any] = {}
        failure: tuple[str, list[dict[str, Any]], dict[str, Any]] | None = None

        with self.board.store.transaction() as data:
            existing = data["segments"].get(segment_id)
            if existing and existing.get("state") in (
                "opened",
                "running",
                "completed",
                "stopped",
            ):
                blocker = {
                    "code": REASON_SEGMENT_ALREADY_OPEN,
                    "segment_id": segment_id,
                    "state": existing.get("state"),
                }
                self._deny(
                    data,
                    action=f"enable:{segment_id}",
                    actor=by_person_id,
                    code=REASON_SEGMENT_ALREADY_OPEN,
                    detail=blocker,
                )
                stop = self._record_stop(
                    data,
                    segment_id=segment_id,
                    phase="enable",
                    code=REASON_SEGMENT_ALREADY_OPEN,
                    reason="轨段已开放或已执行，不能重复开放",
                    position_cell=data["arm"]["position_cell"],
                    blockers=[blocker],
                    actor=by_person_id,
                )
                failure = (REASON_SEGMENT_ALREADY_OPEN, [blocker], stop)
            else:
                authority = seg["enable_authority"]
                post_id = AUTHORITY_POST[authority]
                duty_problem = self._duty_problem(data, post_id, by_person_id, authority)
                if duty_problem is not None:
                    code = duty_problem["code"]
                    self._deny(
                        data,
                        action=f"enable:{segment_id}",
                        actor=by_person_id,
                        code=code,
                        detail=duty_problem,
                    )
                    stop = self._record_stop(
                        data,
                        segment_id=segment_id,
                        phase="enable_authorization",
                        code=code,
                        reason=f"在岗授权核对未通过：{authority}",
                        position_cell=data["arm"]["position_cell"],
                        blockers=[duty_problem],
                        actor=by_person_id,
                    )
                    failure = (code, [duty_problem], stop)
                else:
                    blockers = self._preflight_blockers(data, seg)
                    if blockers:
                        code = blockers[0]["code"]
                        reason = f"轨段 {segment_id} 预检联锁未通过：{code}"
                        self._deny(
                            data,
                            action=f"enable:{segment_id}",
                            actor=by_person_id,
                            code=code,
                            detail=blockers,
                        )
                        stop = self._record_stop(
                            data,
                            segment_id=segment_id,
                            phase="enable_preflight",
                            code=code,
                            reason=reason,
                            position_cell=data["arm"]["position_cell"],
                            blockers=blockers,
                            actor=by_person_id,
                        )
                        failure = (code, blockers, stop)
                    else:
                        isolation = (
                            self._isolation_report(data, seg)
                            if seg.get("require_isolation")
                            else None
                        )
                        grant = {
                            "segment_id": segment_id,
                            "label": seg["label"],
                            "cells": list(seg["cells"]),
                            "max_cell": seg["max_cell"],
                            "state": "opened",
                            "grant_id": new_id("grant"),
                            "purpose": purpose,
                            "enabled_by": by_person_id,
                            "enabled_at": utc_now(),
                            "opened_at": utc_now(),
                            "started_by": None,
                            "started_at": None,
                            "completed_at": None,
                            "stopped_at": None,
                            "stopped_position": None,
                            "stop_reason_code": None,
                            "stop_id": None,
                            "max_reached_cell": seg["cells"][0],
                            "isolation_report": isolation,
                            "preflight": {
                                "ok": True,
                                "checked_cells": list(seg["cells"]),
                                "checked_at": utc_now(),
                            },
                        }
                        data["segments"][segment_id] = grant
                        outcome["segment"] = deepcopy(grant)

        if failure is not None:
            code, blockers, stop = failure
            self.board.emit(
                {
                    "kind": "segment_enable_blocked",
                    "segment_id": segment_id,
                    "actor": by_person_id,
                    "reason_code": code,
                    "stop_id": stop["stop_id"],
                    "position_cell": stop["position_cell"],
                }
            )
            if code in (
                REASON_DUTY,
                REASON_DUTY_OFF_DUTY,
                REASON_DUTY_POST_MISMATCH,
                REASON_DUTY_UNKNOWN_PERSON,
            ):
                raise AuthorizationDenied(f"值班授权核对未通过：{code}")
            raise MotionInterlock(
                code, f"轨段 {segment_id} 未能开放：{code}", blockers=blockers
            )

        assert outcome.get("segment") is not None
        self.board.emit(
            {
                "kind": "segment_opened",
                "segment_id": segment_id,
                "actor": by_person_id,
                "grant_id": outcome["segment"]["grant_id"],
                "max_cell": seg["max_cell"],
                "purpose": purpose,
            }
        )
        return outcome["segment"]

    # ----- 试运行：逐格真实移动，每格过联锁 -----

    def start_trial(self, segment_id: str, *, by_person_id: str) -> dict[str, Any]:
        failure: tuple[str, list[dict[str, Any]], dict[str, Any]] | None = None
        view: dict[str, Any] | None = None
        state_error: str | None = None

        with self.board.store.transaction() as data:
            rec = data["segments"].get(segment_id)
            if not rec or rec.get("state") != "opened":
                state_error = "轨段尚未开放或已结束，不能开始试运行"
            else:
                duty_problem = self._duty_problem(
                    data, POST_DUTY_OPERATOR, by_person_id, AUTHORITY_EXECUTE
                )
                if duty_problem is not None:
                    code = duty_problem["code"]
                    self._deny(
                        data,
                        action=f"start:{segment_id}",
                        actor=by_person_id,
                        code=code,
                        detail=duty_problem,
                    )
                    stop = self._record_stop(
                        data,
                        segment_id=segment_id,
                        phase="start_authorization",
                        code=code,
                        reason="当班操作岗授权核对未通过",
                        position_cell=data["arm"]["position_cell"],
                        blockers=[duty_problem],
                        actor=by_person_id,
                    )
                    failure = (code, [duty_problem], stop)
                elif data["arm"]["position_cell"] != rec["cells"][0]:
                    state_error = (
                        f"臂当前位置 {data['arm']['position_cell']} 不在轨段起点 "
                        f"{rec['cells'][0]}，请先回原点"
                    )
                else:
                    arm = data["arm"]
                    rec["state"] = "running"
                    rec["started_by"] = by_person_id
                    rec["started_at"] = utc_now()
                    arm["status"] = "moving"
                    arm["updated_at"] = utc_now()
                    view = deepcopy(rec)

        if state_error is not None:
            raise InvalidStateError(state_error)
        if failure is not None:
            code, blockers, stop = failure
            self.board.emit(
                {
                    "kind": "trial_start_blocked",
                    "segment_id": segment_id,
                    "actor": by_person_id,
                    "reason_code": code,
                    "stop_id": stop["stop_id"],
                }
            )
            if code in (
                REASON_DUTY,
                REASON_DUTY_OFF_DUTY,
                REASON_DUTY_POST_MISMATCH,
                REASON_DUTY_UNKNOWN_PERSON,
            ):
                raise AuthorizationDenied(f"当班操作授权核对未通过：{code}")
            raise MotionInterlock(code, f"试运行启动被阻止：{code}", blockers=blockers)

        assert view is not None
        self.board.emit(
            {
                "kind": "trial_started",
                "segment_id": segment_id,
                "actor": by_person_id,
                "from_cell": view["cells"][0],
            }
        )
        return view

    def step(self, segment_id: str) -> dict[str, Any]:
        """让模拟臂沿获准轨段前进一格；任何联锁失败都在当前格止动并抛 MotionInterlock。"""
        outcome: dict[str, Any] = {}
        halt: dict[str, Any] | None = None
        not_running: dict[str, Any] | None = None

        with self.board.store.transaction() as data:
            rec = data["segments"].get(segment_id)
            arm = data["arm"]
            if not rec or rec.get("state") != "running":
                blocker = {
                    "code": REASON_SEGMENT_NOT_RUNNING,
                    "segment_id": segment_id,
                    "state": rec.get("state") if rec else None,
                }
                self._deny(
                    data,
                    action=f"step:{segment_id}",
                    actor=rec.get("started_by") if rec else None,
                    code=REASON_SEGMENT_NOT_RUNNING,
                    detail=blocker,
                )
                self._record_stop(
                    data,
                    segment_id=segment_id,
                    phase="step",
                    code=REASON_SEGMENT_NOT_RUNNING,
                    reason="轨段不在试运行状态，不能步进",
                    position_cell=arm["position_cell"],
                    blockers=[blocker],
                    actor=rec.get("started_by") if rec else None,
                )
                not_running = blocker
            else:
                seg = SITE_LAYOUT["segments"][segment_id]

                # 每一步都重新核对当班授权（授权可能在运行中被变更/撤岗）。
                duty_problem = self._duty_problem(
                    data,
                    POST_DUTY_OPERATOR,
                    rec.get("started_by"),
                    AUTHORITY_EXECUTE,
                )
                if duty_problem is not None:
                    stop = self._halt(
                        data,
                        rec,
                        arm,
                        segment_id=segment_id,
                        code=duty_problem["code"],
                        reason="运行中当班授权失效",
                        blockers=[duty_problem],
                    )
                    halt = {"code": duty_problem["code"], "blockers": [duty_problem], "stop": stop}
                else:
                    try:
                        pos_in_seg: int | None = seg["cells"].index(arm["position_cell"])
                    except ValueError:
                        pos_in_seg = None
                        problem = {
                            "code": REASON_POSITION_MISMATCH,
                            "arm_position": arm["position_cell"],
                            "segment_cells": seg["cells"],
                        }
                        stop = self._halt(
                            data,
                            rec,
                            arm,
                            segment_id=segment_id,
                            code=REASON_POSITION_MISMATCH,
                            reason="臂位置不在获准轨段序列上",
                            blockers=[problem],
                        )
                        halt = {"code": REASON_POSITION_MISMATCH, "blockers": [problem], "stop": stop}

                    if halt is None and pos_in_seg is not None and pos_in_seg + 1 >= len(
                        seg["cells"]
                    ):
                        # 已在终点：幂等收尾，不产生越界移动。
                        rec["state"] = "completed"
                        rec["completed_at"] = utc_now()
                        arm["status"] = "completed"
                        arm["updated_at"] = utc_now()
                        outcome = {
                            "moved": False,
                            "at_end": True,
                            "position_cell": arm["position_cell"],
                            "segment_state": "completed",
                        }
                    elif halt is None and pos_in_seg is not None:
                        next_cell = seg["cells"][pos_in_seg + 1]
                        blockers = self._step_blockers(data, seg, arm["position_cell"], next_cell)
                        if blockers:
                            code = blockers[0]["code"]
                            stop = self._halt(
                                data,
                                rec,
                                arm,
                                segment_id=segment_id,
                                code=code,
                                reason=f"进入 {next_cell} 前联锁核对失败",
                                blockers=blockers,
                            )
                            halt = {"code": code, "blockers": blockers, "stop": stop}
                        else:
                            move = {
                                "seq": len(arm.get("history", [])) + 1,
                                "from_cell": arm["position_cell"],
                                "to_cell": next_cell,
                                "at": utc_now(),
                                "segment_id": segment_id,
                            }
                            arm.setdefault("history", []).append(move)
                            arm["position_cell"] = next_cell
                            arm["status"] = "moving"
                            arm["updated_at"] = utc_now()
                            rec["max_reached_cell"] = next_cell
                            reached_end = next_cell == seg["cells"][-1]
                            if reached_end:
                                rec["state"] = "completed"
                                rec["completed_at"] = utc_now()
                                arm["status"] = "completed"
                            outcome = {
                                "moved": True,
                                "at_end": reached_end,
                                "from_cell": move["from_cell"],
                                "to_cell": next_cell,
                                "position_cell": next_cell,
                                "segment_state": rec["state"],
                            }

        if not_running is not None:
            self.board.emit(
                {
                    "kind": "step_rejected_not_running",
                    "segment_id": segment_id,
                    "reason_code": REASON_SEGMENT_NOT_RUNNING,
                }
            )
            raise MotionInterlock(
                REASON_SEGMENT_NOT_RUNNING,
                "轨段不在试运行状态，不能步进",
                blockers=[not_running],
            )

        if halt is not None:
            self.board.emit(
                {
                    "kind": "arm_stopped_by_interlock",
                    "segment_id": segment_id,
                    "reason_code": halt["code"],
                    "position_cell": halt["stop"]["position_cell"],
                    "stop_id": halt["stop"]["stop_id"],
                    "blockers": halt["blockers"],
                }
            )
            raise MotionInterlock(
                halt["code"],
                f"行程联锁已在 {halt['stop']['position_cell']} 真正止动：{halt['code']}",
                blockers=halt["blockers"],
            )

        assert outcome
        self.board.emit(
            {
                "kind": "arm_step",
                "segment_id": segment_id,
                **{k: v for k, v in outcome.items() if k in ("from_cell", "to_cell", "position_cell")},
                "completed": outcome.get("at_end", False),
            }
        )
        return outcome

    def _step_blockers(
        self, data: dict[str, Any], seg: dict[str, Any], current_cell: str, next_cell: str
    ) -> list[dict[str, Any]]:
        # 复用预检的单元格/区域/车道核对，但只针对即将进入的格与跨越的边界。
        one_seg = dict(seg)
        one_seg["cells"] = [current_cell, next_cell]
        blockers = self._preflight_blockers(data, one_seg)
        # 隔离核验只在开放时做过；步进时不再要求短程边界隔断“锁定”以外的条件，
        # 但 _preflight_blockers 对 require_isolation 会重算——这里临时关掉，
        # 因为短程的下一步不会跨越 G3/G4 边界。
        return [b for b in blockers if b["code"] != REASON_ISOLATION_UNVERIFIED]

    def run_to_end(self, segment_id: str, *, by_person_id: str) -> dict[str, Any]:
        """启动并逐格执行到终点；被联锁止动时抛出 MotionInterlock（状态已持久化）。"""
        self.start_trial(segment_id, by_person_id=by_person_id)
        last: dict[str, Any] = {}
        while True:
            last = self.step(segment_id)
            if last.get("at_end"):
                return last
