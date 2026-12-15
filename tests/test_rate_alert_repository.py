from unittest.mock import MagicMock

from app.repositories.rate_alert_repository import RateAlertRepository


def test_acknowledge_for_pair_commits_when_rows_updated():
    db = MagicMock()
    query = db.query.return_value
    filtered = query.filter.return_value
    filtered.update.return_value = 2

    repo = RateAlertRepository(db)
    count = repo.acknowledge_for_pair(42)

    assert count == 2
    db.commit.assert_called_once()


def test_acknowledge_for_pair_skips_commit_when_none_updated():
    db = MagicMock()
    query = db.query.return_value
    filtered = query.filter.return_value
    filtered.update.return_value = 0

    repo = RateAlertRepository(db)
    count = repo.acknowledge_for_pair(42)

    assert count == 0
    db.commit.assert_not_called()
