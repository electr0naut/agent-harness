import sqlite3

from harness.usage import table, usage


def test_usage_groups_sessions_since_a_time(tmp_path):
    p = tmp_path / "planner"
    p.mkdir()
    con = sqlite3.connect(p / "state.db")
    con.execute(
        "CREATE TABLE sessions (model TEXT, billing_provider TEXT, api_call_count INT,"
        " input_tokens INT, output_tokens INT, actual_cost_usd REAL, estimated_cost_usd REAL,"
        " started_at REAL, ended_at REAL)"
    )
    con.executemany(
        "INSERT INTO sessions VALUES (?,?,?,?,?,?,?,?,?)",
        [
            ("qwen3.7-plus", "alibaba", 5, 100, 10, None, 0.01, 200, 260),
            ("qwen3.7-plus", "alibaba", 3, 50, 5, None, 0.02, 300, 340),
            ("old", "x", 1, 1, 1, None, 9.0, 10, 20),
        ],
    )
    con.commit()
    con.close()
    rows = usage(tmp_path, 100)
    assert rows == [("planner", "qwen3.7-plus", "alibaba", 2, 8, 150, 15, 0.03, 100.0)]
    assert "| planner | qwen3.7-plus | alibaba | 2 | 8 | 150 | 15 | 0.0300 | 100 |" in table(rows)
