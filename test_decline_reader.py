import ast
import json
from pathlib import Path
import unittest

import pandas as pd


class _RpcResponse:
    def __init__(self, data):
        self.data = data

    def execute(self):
        return self


class Query:
    """Fake Supabase client for the compact history RPC."""

    def __init__(self, rows, rpc_data=None):
        self.rows = rows
        self.rpc_data = rpc_data if rpc_data is not None else [{"history": self._history(rows)}]

    @staticmethod
    def _history(rows):
        return [
            {
                "date": row["date"],
                "ALIAS": row["ALIAS"],
                "UNIQUEID": row["UNIQUEID"],
                "OIL": row.get("OIL"),
                "WATER": row.get("WATER"),
                "row_count": row.get("row_count", 1),
            }
            for row in rows
        ]

    def rpc(self, function_name, params=None):
        self.function_name = function_name
        self.params = params
        return _RpcResponse(self.rpc_data)


def reader(client):
    tree = ast.parse(Path(__file__).with_name("database.py").read_text(encoding="utf-8"))
    fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "read_decline_window")
    fn.decorator_list = []
    module = ast.fix_missing_locations(ast.Module(body=[fn], type_ignores=[]))
    namespace = {"pd": pd, "get_supabase": lambda: client}
    exec(compile(module, "database.py", "exec"), namespace)
    return namespace["read_decline_window"]


class ReaderTests(unittest.TestCase):
    def test_compact_history_expands_row_count_and_preserves_nulls(self):
        rows = [
            {"date": "2026-08-30", "ALIAS": "M-0", "UNIQUEID": "M-0:AllLayer", "OIL": None, "WATER": 0},
            {"date": "2026-08-30", "ALIAS": "M-1", "UNIQUEID": "M-1:AllLayer", "OIL": None, "WATER": 0, "row_count": 2},
            {"date": "2026-08-30", "ALIAS": "M-2", "UNIQUEID": "M-2:AllLayer", "OIL": None, "WATER": 0},
        ]
        query = Query(rows)
        df = reader(query)("2026-08-30")

        self.assertEqual(len(df), 4)  # 1 + 2 + 1
        self.assertTrue(df.OIL.isna().all())
        self.assertEqual(query.function_name, "dashboard_water_cut_history_compact")
        self.assertEqual(query.params["p_start_date"], "2026-07-06")
        self.assertEqual(query.params["p_end_date"], "2026-08-30")

    def test_empty_returns_schema(self):
        df = reader(Query([], rpc_data=[{"history": []}]))("2026-08-30")
        self.assertTrue(df.empty)
        self.assertIn("UNIQUEID", df)
        self.assertEqual(list(df.columns), ["date", "ALIAS", "UNIQUEID", "OIL", "WATER"])

    def test_compact_history_accepts_json_string(self):
        rows = [{"date": "2026-08-30", "ALIAS": "M-0", "UNIQUEID": "M-0:AllLayer", "OIL": 10, "WATER": 5}]
        payload = [
            {
                "date": row["date"],
                "ALIAS": row["ALIAS"],
                "UNIQUEID": row["UNIQUEID"],
                "OIL": row["OIL"],
                "WATER": row["WATER"],
                "row_count": row.get("row_count", 1),
            }
            for row in rows
        ]
        query = Query(rows, rpc_data=[{"history": json.dumps(payload)}])
        df = reader(query)("2026-08-30")

        self.assertEqual(len(df), 1)
        self.assertEqual(df.iloc[0]["OIL"], 10)
        self.assertEqual(df.iloc[0]["WATER"], 5)


if __name__ == "__main__":
    unittest.main()