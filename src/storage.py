"""SQLite storage for every voice event and every voice / stream / camera session.

Times are stored twice: as TSI text ('YYYY-MM-DD HH:MM:SS') for reading and
grouping, and as unix seconds for range math. Durations are stored in seconds.
Closed sessions are also split into clock-hour buckets (session_hours) so
"which hours" questions stay correct across hour and midnight boundaries.
"""
import json
import os
import sqlite3
from datetime import timedelta

from timeutil import fmt_ts, from_unix, split_into_hours, store_to_display, tsi_hour

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    user_id      INTEGER PRIMARY KEY,
    name         TEXT,
    display_name TEXT,
    first_seen   TEXT,
    last_seen    TEXT
);

CREATE TABLE IF NOT EXISTS events (
    id                INTEGER PRIMARY KEY,
    ts                TEXT NOT NULL,          -- TSI
    ts_unix           REAL NOT NULL,
    event             TEXT NOT NULL,          -- voice_join, voice_move, stream_start, self_mute_on, bot_start, ...
    user_id           INTEGER,
    user_name         TEXT,
    channel_id        INTEGER,
    channel_name      TEXT,
    from_channel_id   INTEGER,
    from_channel_name TEXT,
    detail            TEXT                    -- JSON, optional
);
CREATE INDEX IF NOT EXISTS idx_events_ts   ON events (ts_unix);
CREATE INDEX IF NOT EXISTS idx_events_user ON events (user_id, ts_unix);

CREATE TABLE IF NOT EXISTS sessions (
    id              INTEGER PRIMARY KEY,
    kind            TEXT NOT NULL CHECK (kind IN ('voice', 'stream', 'camera')),
    user_id         INTEGER NOT NULL,
    user_name       TEXT,
    channel_id      INTEGER,
    channel_name    TEXT,
    is_afk          INTEGER NOT NULL DEFAULT 0,   -- voice session in the excluded (AFK) channel
    started_at      TEXT NOT NULL,                -- TSI
    started_unix    REAL NOT NULL,
    ended_at        TEXT,                         -- TSI, NULL while open
    ended_unix      REAL,
    duration_sec    INTEGER,
    end_reason      TEXT,                         -- leave, move, stop, bot_offline
    start_estimated INTEGER NOT NULL DEFAULT 0    -- 1: already active when the bot started
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_sessions_one_open ON sessions (kind, user_id) WHERE ended_unix IS NULL;
CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions (user_id, kind, started_unix);

CREATE TABLE IF NOT EXISTS session_hours (
    session_id INTEGER NOT NULL REFERENCES sessions (id),
    kind       TEXT NOT NULL,
    user_id    INTEGER NOT NULL,
    is_afk     INTEGER NOT NULL DEFAULT 0,
    hour_start TEXT NOT NULL,      -- TSI 'YYYY-MM-DD HH:00:00'
    day        TEXT NOT NULL,      -- TSI 'YYYY-MM-DD'
    hour       INTEGER NOT NULL,   -- 0-23
    weekday    INTEGER NOT NULL,   -- 0 = Monday
    seconds    INTEGER NOT NULL,
    PRIMARY KEY (session_id, hour_start)
);
CREATE INDEX IF NOT EXISTS idx_hours_kind ON session_hours (kind, hour_start);

-- Discord status (online / idle / dnd / offline), one row per stretch in one status. Bot accounts are never stored.
CREATE TABLE IF NOT EXISTS presence_sessions (
    id              INTEGER PRIMARY KEY,
    user_id         INTEGER NOT NULL,
    user_name       TEXT,
    status          TEXT NOT NULL,                -- online, idle, dnd, offline (invisible shows as offline)
    client_status   TEXT,                         -- JSON {"desktop"|"mobile"|"web": status} at the start
    started_at      TEXT NOT NULL,                -- TSI
    started_unix    REAL NOT NULL,
    ended_at        TEXT,                         -- TSI, NULL while open
    ended_unix      REAL,
    duration_sec    INTEGER,
    end_reason      TEXT,                         -- change, bot_offline, not_listed, bot_account
    start_estimated INTEGER NOT NULL DEFAULT 0    -- 1: first seen at a list sync, real start unknown
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_presence_one_open ON presence_sessions (user_id) WHERE ended_unix IS NULL;
CREATE INDEX IF NOT EXISTS idx_presence_user ON presence_sessions (user_id, started_unix);

CREATE TABLE IF NOT EXISTS presence_hours (
    session_id INTEGER NOT NULL REFERENCES presence_sessions (id),
    user_id    INTEGER NOT NULL,
    status     TEXT NOT NULL,
    hour_start TEXT NOT NULL,      -- TSI 'YYYY-MM-DD HH:00:00'
    day        TEXT NOT NULL,
    hour       INTEGER NOT NULL,
    weekday    INTEGER NOT NULL,   -- 0 = Monday
    seconds    INTEGER NOT NULL,
    PRIMARY KEY (session_id, hour_start)
);
CREATE INDEX IF NOT EXISTS idx_presence_hours ON presence_hours (status, hour_start);

-- Accounts Discord flags as bots: nothing about them is recorded or notified.
CREATE TABLE IF NOT EXISTS bot_accounts (
    user_id    INTEGER PRIMARY KEY,
    name       TEXT,
    first_seen TEXT
);

CREATE TABLE IF NOT EXISTS bot_state (
    key   TEXT PRIMARY KEY,
    value TEXT
);
"""


class Storage:
    def __init__(self, path):
        self.path = path
        if path != ':memory:':
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('PRAGMA journal_size_limit=1048576')   # shrink the -wal file back to <=1 MB after checkpoints
        self.db.execute('PRAGMA foreign_keys=ON')
        self.db.executescript(SCHEMA)
        self.db.commit()

    def close(self):
        self.db.close()

    # --- key/value state -------------------------------------------------
    def get_state(self, key, default=None):
        row = self.db.execute('SELECT value FROM bot_state WHERE key = ?', (key,)).fetchone()
        return row['value'] if row else default

    def set_state(self, key, value):
        self.db.execute('INSERT INTO bot_state (key, value) VALUES (?, ?) '
                        'ON CONFLICT(key) DO UPDATE SET value = excluded.value', (key, None if value is None else str(value)))
        self.db.commit()

    # --- users and events ------------------------------------------------
    def upsert_user(self, user_id, name, display_name, at):
        ts = fmt_ts(at)
        self.db.execute(
            'INSERT INTO users (user_id, name, display_name, first_seen, last_seen) VALUES (?, ?, ?, ?, ?) '
            'ON CONFLICT(user_id) DO UPDATE SET name = excluded.name, display_name = excluded.display_name, '
            'last_seen = excluded.last_seen',
            (user_id, name, display_name, ts, ts))
        self.db.commit()

    def log_event(self, at, event, user_id=None, user_name=None, channel=None, from_channel=None, detail=None):
        self.db.execute(
            'INSERT INTO events (ts, ts_unix, event, user_id, user_name, channel_id, channel_name, '
            'from_channel_id, from_channel_name, detail) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
            (fmt_ts(at), at.timestamp(), event, user_id, user_name,
             channel.id if channel else None, channel.name if channel else None,
             from_channel.id if from_channel else None, from_channel.name if from_channel else None,
             json.dumps(detail, ensure_ascii=False) if detail else None))
        self.db.commit()

    # --- sessions --------------------------------------------------------
    def open_session(self, kind, user_id, user_name, channel, is_afk, at, estimated=False):
        cur = self.db.execute(
            'INSERT INTO sessions (kind, user_id, user_name, channel_id, channel_name, is_afk, '
            'started_at, started_unix, start_estimated) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
            (kind, user_id, user_name, channel.id if channel else None, channel.name if channel else None,
             int(bool(is_afk)), fmt_ts(at), at.timestamp(), int(bool(estimated))))
        self.db.commit()
        return cur.lastrowid

    def get_open(self, kind, user_id):
        return self.db.execute('SELECT * FROM sessions WHERE kind = ? AND user_id = ? AND ended_unix IS NULL',
                               (kind, user_id)).fetchone()

    def open_sessions(self):
        return self.db.execute('SELECT * FROM sessions WHERE ended_unix IS NULL ORDER BY started_unix').fetchall()

    def close_session(self, session_id, at, reason):
        """Close a session, write its hourly buckets, return its duration in seconds."""
        row = self.db.execute('SELECT * FROM sessions WHERE id = ?', (session_id,)).fetchone()
        if row is None or row['ended_unix'] is not None:
            return None
        end_unix = max(at.timestamp(), row['started_unix'])
        duration = end_unix - row['started_unix']
        self.db.execute('UPDATE sessions SET ended_at = ?, ended_unix = ?, duration_sec = ?, end_reason = ? WHERE id = ?',
                        (fmt_ts(from_unix(end_unix)), end_unix, int(round(duration)), reason, session_id))
        self.db.executemany(
            'INSERT OR REPLACE INTO session_hours (session_id, kind, user_id, is_afk, hour_start, day, hour, weekday, seconds) '
            'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
            [(session_id, row['kind'], row['user_id'], row['is_afk'], fmt_ts(h), h.strftime('%Y-%m-%d'),
              h.hour, h.weekday(), int(round(sec)))
             for h, sec in split_into_hours(row['started_unix'], end_unix)])
        self.db.commit()
        return duration

    def close_open(self, kind, user_id, at, reason):
        row = self.get_open(kind, user_id)
        return self.close_session(row['id'], at, reason) if row else None

    # --- bot accounts ----------------------------------------------------
    def bot_ids(self):
        return {r[0] for r in self.db.execute('SELECT user_id FROM bot_accounts')}

    def add_bots(self, bots, at):
        """bots: {user_id: name}. Returns the IDs that were new."""
        known = self.bot_ids()
        new = {uid: name for uid, name in bots.items() if uid not in known}
        if new:
            self.db.executemany('INSERT OR IGNORE INTO bot_accounts (user_id, name, first_seen) VALUES (?, ?, ?)',
                                [(uid, name, fmt_ts(at)) for uid, name in new.items()])
            self.db.commit()
        return set(new)

    def drop_open_sessions(self, user_ids):
        """Delete still-open voice/stream/camera/status rows of these users (estimated rows opened before we knew
        they were bots). Open rows have no hourly buckets yet. Returns the number deleted."""
        ids = list(user_ids)
        if not ids:
            return 0
        marks = ','.join('?' * len(ids))
        n = self.db.execute(f'DELETE FROM sessions WHERE ended_unix IS NULL AND user_id IN ({marks})', ids).rowcount
        n += self.db.execute(f'DELETE FROM presence_sessions WHERE ended_unix IS NULL AND user_id IN ({marks})',
                             ids).rowcount
        if n:
            self.db.commit()
        else:
            self.db.rollback()
        return n

    # --- Discord status --------------------------------------------------
    def open_presence(self, user_id, user_name, status, client_status, at, estimated=False):
        cur = self.db.execute(
            'INSERT INTO presence_sessions (user_id, user_name, status, client_status, started_at, started_unix, '
            'start_estimated) VALUES (?, ?, ?, ?, ?, ?, ?)',
            (user_id, user_name, status, json.dumps(client_status, sort_keys=True) if client_status else None,
             fmt_ts(at), at.timestamp(), int(bool(estimated))))
        self.db.commit()
        return cur.lastrowid

    def get_open_presence(self, user_id):
        return self.db.execute('SELECT * FROM presence_sessions WHERE user_id = ? AND ended_unix IS NULL',
                               (user_id,)).fetchone()

    def open_presences(self):
        return self.db.execute('SELECT * FROM presence_sessions WHERE ended_unix IS NULL').fetchall()

    def close_presence(self, session_id, at, reason):
        """Close a status row, write its hourly buckets, return its duration in seconds."""
        row = self.db.execute('SELECT * FROM presence_sessions WHERE id = ?', (session_id,)).fetchone()
        if row is None or row['ended_unix'] is not None:
            return None
        end_unix = max(at.timestamp(), row['started_unix'])
        duration = end_unix - row['started_unix']
        self.db.execute('UPDATE presence_sessions SET ended_at = ?, ended_unix = ?, duration_sec = ?, end_reason = ? '
                        'WHERE id = ?', (fmt_ts(from_unix(end_unix)), end_unix, int(round(duration)), reason, session_id))
        self.db.executemany(
            'INSERT OR REPLACE INTO presence_hours (session_id, user_id, status, hour_start, day, hour, weekday, seconds) '
            'VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
            [(session_id, row['user_id'], row['status'], fmt_ts(h), h.strftime('%Y-%m-%d'), h.hour, h.weekday(),
              int(round(sec)))
             for h, sec in split_into_hours(row['started_unix'], end_unix)])
        self.db.commit()
        return duration

    # --- statistics ------------------------------------------------------
    def _buckets(self, kind, since, until, include_afk):
        """Yield (user_id, hour_start_text, seconds) for closed + still-open sessions within [since, until).

        Stored buckets are whole TSI hours. A period edge that falls inside a TSI hour (a time zone like India,
        UTC+5:30, or "now") makes that hour partial: it is counted from the sessions themselves, clipped to the
        period, so no time outside [since, until) is added and none inside is lost."""
        afk_sql = '' if include_afk else ' AND is_afk = 0'
        hi = tsi_hour(until)                                  # buckets before hi are whole and inside
        lo = tsi_hour(since) if since is not None else None
        lo_partial = since is not None and lo.timestamp() != since.timestamp()
        full_lo = lo + timedelta(hours=1) if lo_partial else lo
        params = [kind, fmt_ts(full_lo) if full_lo else '0000', fmt_ts(hi)]
        for r in self.db.execute('SELECT user_id, hour_start, seconds FROM session_hours '
                                 'WHERE kind = ? AND hour_start >= ? AND hour_start < ?' + afk_sql, params):
            yield r['user_id'], r['hour_start'], r['seconds']
        for s in self.db.execute('SELECT * FROM sessions WHERE kind = ? AND ended_unix IS NULL' + afk_sql, (kind,)):
            for h, sec in split_into_hours(s['started_unix'], until.timestamp()):
                if (full_lo is None or h >= full_lo) and h < hi:
                    yield s['user_id'], fmt_ts(h), sec
        # partial edge hours: [since, end of its hour) and [start of until's hour, until)
        edges = []
        if lo_partial and lo == hi:
            edges.append((lo, since.timestamp(), until.timestamp()))
        else:
            if lo_partial:
                edges.append((lo, since.timestamp(), full_lo.timestamp()))
            if hi.timestamp() != until.timestamp():
                edges.append((hi, hi.timestamp(), until.timestamp()))
        for hour, a, b in edges:
            for s in self.db.execute('SELECT user_id, started_unix, ended_unix FROM sessions WHERE kind = ? '
                                     'AND started_unix < ? AND (ended_unix IS NULL OR ended_unix > ?)' + afk_sql,
                                     (kind, b, a)):
                end = s['ended_unix'] if s['ended_unix'] is not None else until.timestamp()
                sec = min(end, b) - max(s['started_unix'], a)
                if sec > 0:
                    yield s['user_id'], fmt_ts(hour), sec

    def totals_by_user(self, kind, since, until, include_afk=False):
        totals = {}
        for user_id, _, sec in self._buckets(kind, since, until, include_afk):
            totals[user_id] = totals.get(user_id, 0) + sec
        return sorted(totals.items(), key=lambda kv: kv[1], reverse=True)

    def totals_by_hour(self, kind, since, until, include_afk=False):
        """Seconds per hour of day (0-23) in the display time zone (buckets are stored as TSI hours)."""
        totals = {}
        for _, hour_start, sec in self._buckets(kind, since, until, include_afk):
            hour = store_to_display(hour_start).hour
            totals[hour] = totals.get(hour, 0) + sec
        return sorted(totals.items(), key=lambda kv: kv[1], reverse=True)

    def user_names(self):
        # member.name, the same name the notifications use
        return {r['user_id']: r['name'] for r in self.db.execute('SELECT user_id, name FROM users')}

    def user_aliases(self):
        """{user_id: (name, display_name)} for matching a user typed by name."""
        return {r['user_id']: tuple(n for n in (r['name'], r['display_name']) if n)
                for r in self.db.execute('SELECT user_id, name, display_name FROM users')}

    def counts(self):
        one = lambda sql: self.db.execute(sql).fetchone()[0]
        return {
            'events': one('SELECT COUNT(*) FROM events'),
            'sessions': one('SELECT COUNT(*) FROM sessions'),
            'open_sessions': one('SELECT COUNT(*) FROM sessions WHERE ended_unix IS NULL'),
            'users': one('SELECT COUNT(*) FROM users'),
        }

    def size_bytes(self):
        if self.path == ':memory:':
            return 0
        return sum(os.path.getsize(p) for p in (self.path, self.path + '-wal') if os.path.exists(p))
