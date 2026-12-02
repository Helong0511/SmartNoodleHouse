"""Point-ledger historical balance snapshots must be labelled honestly."""

import pytest

from app.api.miniprogram_customer import _point_ledger_snapshot_metadata


@pytest.mark.parametrize(
    ("origin_id", "current_id", "expected"),
    [
        (
            10,
            10,
            {
                "is_merged_history": False,
                "balance_after_label": "流水发生后积分余额",
            },
        ),
        (
            10,
            20,
            {
                "is_merged_history": True,
                "balance_after_label": "合并前账户历史积分余额快照",
            },
        ),
        (
            None,
            20,
            {
                "is_merged_history": None,
                "balance_after_label": "历史来源未知的积分余额快照",
            },
        ),
    ],
)
def test_point_ledger_snapshot_metadata(origin_id, current_id, expected):
    assert _point_ledger_snapshot_metadata(origin_id, current_id) == expected


def test_point_ledger_snapshot_metadata_does_not_expose_source_identity():
    result = _point_ledger_snapshot_metadata(10, 20)
    assert set(result) == {"is_merged_history", "balance_after_label"}
