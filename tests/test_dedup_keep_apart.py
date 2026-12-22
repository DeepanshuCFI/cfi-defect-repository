"""A pair a reviewer has un-merged must stay apart.

On 22 Dec 2026 four published reports were restored after dedup merged them into
other records (two into records that are not public, two into different crashes in
the same town). The match rule is date, distance and casualties only, so without a
marker the next run merges the same pairs again.
"""
from pipeline.processing import dedup


class _Cur:
    def __init__(self, rows):
        self.rows, self.sql = rows, ""

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        self.sql = sql

    def fetchall(self):
        return self.rows


class _Conn:
    def __init__(self, rows):
        self.cur = _Cur(rows)

    def cursor(self):
        return self.cur


def test_drop_kept_apart_removes_the_pair_in_either_order():
    pairs = [(38833, 39785, 120.0), (10, 11, 5.0), (24757, 13114, 300.0)]
    apart = {frozenset((39785, 38833)), frozenset((13114, 24757))}
    assert dedup.drop_kept_apart(pairs, apart) == [(10, 11, 5.0)]
    assert dedup.drop_kept_apart(pairs, set()) == pairs


def test_kept_apart_reads_split_markers_and_ignores_bad_ones():
    conn = _Conn([(39785, "38833"), (20942, "20957"), (7, None), (8, "not-a-number")])
    assert dedup.kept_apart(conn) == {frozenset((39785, 38833)), frozenset((20942, 20957))}
    assert "keep_apart_from" in conn.cur.sql and "'split'" in conn.cur.sql
