import sqlite3


class Database:
    def __init__(self, url: str):
        self.conn = sqlite3.connect(url)

    def execute(self, sql: str, params=()):
        return self.conn.execute(sql, params)


def get_db() -> Database:
    return Database(":memory:")
