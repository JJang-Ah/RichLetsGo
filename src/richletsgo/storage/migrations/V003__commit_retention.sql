CREATE INDEX uow_commits_expiry ON uow_commits(committed_at, txn_id);
