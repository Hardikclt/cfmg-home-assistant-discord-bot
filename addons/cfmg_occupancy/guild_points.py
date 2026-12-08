"""Persistent guild points and an audit trail of administrator adjustments."""

from contextlib import closing
import sqlite3


MAX_BALANCE = (1 << 63) - 1


class InsufficientPoints(ValueError):
    """Removing the requested points would make the balance negative."""


class GuildPoints:
    def __init__(self, path):
        self.path = path

    def initialize(self):
        with closing(sqlite3.connect(self.path)) as database, database:
            database.executescript('''
                BEGIN IMMEDIATE;
                CREATE TABLE IF NOT EXISTS guild_point_changes (
                    id INTEGER PRIMARY KEY,
                    guild_id INTEGER NOT NULL,
                    member_id INTEGER NOT NULL,
                    admin_id INTEGER NOT NULL,
                    interaction_id INTEGER NOT NULL UNIQUE,
                    delta INTEGER NOT NULL CHECK (delta != 0),
                    reason TEXT,
                    created_at INTEGER NOT NULL,
                    balance_after INTEGER NOT NULL CHECK (balance_after >= 0)
                );
                CREATE INDEX IF NOT EXISTS guild_point_changes_member
                    ON guild_point_changes (guild_id, member_id);
                COMMIT;
            ''')

    def record(self, guild_id, member_id, admin_id, interaction_id, change, reason, created_at):
        if type(change) is not int or not -MAX_BALANCE - 1 <= change <= MAX_BALANCE or not change:
            raise ValueError('A points adjustment must be a nonzero signed integer.')
        if member_id == admin_id:
            raise ValueError('An administrator needs another administrator to change their points.')

        with closing(sqlite3.connect(self.path)) as database, database:
            # Reserve the write lock before checking for a retry or reading the balance.
            database.execute('BEGIN IMMEDIATE')
            existing = database.execute('''
                SELECT balance_after FROM guild_point_changes WHERE interaction_id = ?
            ''', (interaction_id,)).fetchone()
            if existing is not None:
                return existing[0]

            balance = self._balance(database, guild_id, member_id) + change
            if balance < 0:
                raise InsufficientPoints('The member has fewer points than this adjustment removes.')
            if balance > MAX_BALANCE:
                raise ValueError('The adjustment would exceed the maximum points balance.')

            database.execute('''
                INSERT INTO guild_point_changes
                    (guild_id, member_id, admin_id, interaction_id, delta, reason, created_at, balance_after)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ''', (guild_id, member_id, admin_id, interaction_id, change, reason, created_at, balance))
            return balance

    @staticmethod
    def _balance(database, guild_id, member_id):
        row = database.execute('''
            SELECT balance_after FROM guild_point_changes
            WHERE guild_id = ? AND member_id = ? ORDER BY id DESC LIMIT 1
        ''', (guild_id, member_id)).fetchone()
        return row[0] if row is not None else 0

    def balance(self, guild_id, member_id):
        with closing(sqlite3.connect(self.path)) as database:
            return self._balance(database, guild_id, member_id)

    def leaderboard(self, guild_id, limit=10):
        with closing(sqlite3.connect(self.path)) as database:
            return database.execute('''
                SELECT member_id, balance_after FROM guild_point_changes
                WHERE id IN (
                    SELECT MAX(id) FROM guild_point_changes WHERE guild_id = ? GROUP BY member_id
                ) AND balance_after > 0
                ORDER BY balance_after DESC, member_id ASC LIMIT ?
            ''', (guild_id, limit)).fetchall()

    def history(self, guild_id, member_id, limit=5):
        with closing(sqlite3.connect(self.path)) as database:
            return database.execute('''
                SELECT delta, reason, created_at FROM guild_point_changes
                WHERE guild_id = ? AND member_id = ?
                ORDER BY created_at DESC, id DESC LIMIT ?
            ''', (guild_id, member_id, limit)).fetchall()
