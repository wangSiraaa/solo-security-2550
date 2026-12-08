"""A voluntarily abandoned exercise closes its outstanding handoff."""
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

# 允许直接 `python3 known_issues/released.py` 运行：把仓库根目录放到导入路径上。
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from labbench.lab import Lab
from labbench.scenarios import issue_correct_bundle


def check():
    with TemporaryDirectory() as folder:
        lab = Lab.create(Path(folder) / "school", mode="holder")
        people = lab.seed_named_cast()
        ids = [people["a_card"]["card_id"], people["b_card"]["card_id"]]
        desk = lab.bench_a
        bundle = issue_correct_bundle(lab, people, ids, "bench_a", desk.create_challenge("open"))
        _, token = desk.open_seat(
            bundle, resolve_card=lab.resolve_card, verify_identity=lab.verify_identity,
            receipt_book=lab.receipt_book,
        )
        desk.start_operation(token)
        desk.operate_next(token)
        desk.interrupt_operation(token)
        _, handoff = desk.create_handoff_receipt(token, "bench_b")
        seat, _ = desk.exit_seat(token, lab.receipt_book, abandon_interrupted=True)
        assert seat["status"] == "closed" and seat["operation"]["status"] == "abandoned"
        print("Control: the legitimate exit closed the seat and abandoned its exercise.", flush=True)
        outgoing = desk.read_state()["handoff_receipts"]
        assert outgoing[handoff["receipt_id"]]["status"] != "unsettled", (
            "ABANDONED_HANDOFF_PENDING: the released sample remains pending for handoff."
        )


if __name__ == "__main__":
    check()
