"""Persistent equipment wishlist with prices stored as whole cents."""

from contextlib import closing
import re
import sqlite3


_USD_PRICE = re.compile(r'\$?([0-9]{1,9}|[0-9]{1,3}(?:,[0-9]{3}){1,2})(?:\.([0-9]{1,2}))?')


class WishlistInputError(ValueError):
    """A wishlist validation error safe to display in Discord."""


def equipment_name(item):
    name = ' '.join(item.split())
    if not name:
        raise WishlistInputError('Enter an equipment name.')
    return name


def price_in_cents(price):
    if price is None:
        return None
    match = _USD_PRICE.fullmatch(price.strip())
    if not match:
        raise WishlistInputError('Enter a USD price from $0.00 to $999,999,999.99, such as 129.95.')
    dollars, cents = match.groups()
    return 100 * int(dollars.replace(',', '')) + int((cents or '').ljust(2, '0'))


def format_price(price_cents):
    dollars, cents = divmod(price_cents, 100)
    return f'${dollars:,}.{cents:02d}'


class EquipmentWishlist:
    def __init__(self, path):
        self.path = path

    def initialize(self):
        with closing(sqlite3.connect(self.path)) as database, database:
            database.execute('BEGIN IMMEDIATE')
            database.execute('''
                CREATE TABLE IF NOT EXISTS equipment_wishlist (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    guild_id INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    name_key TEXT NOT NULL,
                    price_cents INTEGER CHECK (price_cents >= 0),
                    UNIQUE (guild_id, name_key)
                )
            ''')
            if not any(column[1] == 'priority' for column in database.execute('PRAGMA table_info(equipment_wishlist)')):
                database.execute('''
                    ALTER TABLE equipment_wishlist
                    ADD COLUMN priority TEXT CHECK (priority IN ('high', 'medium', 'low'))
                ''')

    def add(self, guild_id, name, price_cents, priority=None):
        with closing(sqlite3.connect(self.path)) as database, database:
            row = database.execute('''
                INSERT INTO equipment_wishlist (guild_id, name, name_key, price_cents, priority)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT (guild_id, name_key) DO NOTHING
                RETURNING id
            ''', (guild_id, name, name.casefold(), price_cents, priority)).fetchone()
            return row[0] if row else None

    def list_items(self, guild_id, limit, offset):
        with closing(sqlite3.connect(self.path)) as database:
            return database.execute('''
                SELECT id, name, price_cents, priority FROM equipment_wishlist
                WHERE guild_id = ?
                ORDER BY CASE priority WHEN 'high' THEN 1 WHEN 'medium' THEN 2 WHEN 'low' THEN 3 ELSE 4 END, id
                LIMIT ? OFFSET ?
            ''', (guild_id, limit, offset)).fetchall()

    def remove(self, guild_id, item_id):
        with closing(sqlite3.connect(self.path)) as database, database:
            row = database.execute('''
                DELETE FROM equipment_wishlist WHERE guild_id = ? AND id = ? RETURNING name
            ''', (guild_id, item_id)).fetchone()
            return row[0] if row else None

    def set_price(self, guild_id, item_id, price_cents):
        with closing(sqlite3.connect(self.path)) as database, database:
            row = database.execute('''
                UPDATE equipment_wishlist SET price_cents = ?
                WHERE guild_id = ? AND id = ? RETURNING name
            ''', (price_cents, guild_id, item_id)).fetchone()
            return row[0] if row else None

    def set_priority(self, guild_id, item_id, priority):
        with closing(sqlite3.connect(self.path)) as database, database:
            row = database.execute('''
                UPDATE equipment_wishlist SET priority = ?
                WHERE guild_id = ? AND id = ? RETURNING name
            ''', (priority, guild_id, item_id)).fetchone()
            return row[0] if row else None
