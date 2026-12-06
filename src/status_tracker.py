"""Discord status tracking (online / idle / dnd / offline) for the members of the watched server.

A user account gets no PRESENCE_UPDATE events for guild members here: statuses arrive only after
subscribing to the server's member list (gateway op 14, what the official client sends for the member
sidebar). Discord then sends GUILD_MEMBER_LIST_UPDATE with positional ops on a list of group headers
and members:
  SYNC {range, items}   the whole range (sent after subscribing)
  INSERT {index, item}  UPDATE {index, item}   DELETE {index}   INVALIDATE {range}
A status change shows up as DELETE (old group) + INSERT (new group); UPDATE also fires for activity
changes with the status unchanged. We keep a mirror of the list so a DELETE can be tied to a user.

Every status stretch is a row in presence_sessions (+ hourly buckets in presence_hours); every change is a
'status_change' event. Accounts Discord flags as bots and this account itself are never recorded.
A SYNC only records (no messages), so a reconnect doesn't send a burst of notifications.

Hold for going away (owner, 2026-12-03): a change to idle or offline is only remembered in memory for HOLD_SEC.
Back to the previous status within that time -> dropped, as if it never happened (no DB row, no message). Still
away after HOLD_SEC -> written with the original times and notified then, with the time it happened.
The panel does not wait (owner, 2026-12-06: the hold is only for Telegram): status_of() and online_summary() show
the latest status, held changes included.
"""
import asyncio
import collections
import logging

import timeutil
from i18n import LL, T

log = logging.getLogger('status')

STATUS = {'online': '🟢', 'idle': '🌙', 'dnd': '⛔', 'offline': '⚫'}
DEVICES = (('desktop', '💻'), ('mobile', '📱'), ('web', '🌐'))


def status_text(status):
    """(text for "X ... .", the previous status for "⏰ ... for N minutes") in the current language."""
    return {
        'online': (T('went online', 'çevrimiçi oldu'), T('Was online', 'çevrimiçiydi')),
        'idle': (T('is away', 'dışarıda'), T('Was away', 'dışarıdaydı')),
        'dnd': (T('is on Do Not Disturb', 'meşgul'), T('Was on Do Not Disturb', 'meşguldü')),
        'offline': (T('went offline', 'çevrimdışı oldu'), T('Was offline', 'çevrimdışıydı')),
    }[status]


def device_name(key):
    return {'desktop': T('computer', 'bilgisayar'), 'mobile': T('phone', 'telefon'),
            'web': T('browser', 'tarayıcı')}[key]
TIME = "⏰"
AWAY = ('idle', 'offline')
HOLD_SEC = 300
MAX_RANGES = 3            # 300 members; the official client asks for at most a few ranges per channel


def _status(presence):
    status = (presence or {}).get('status') or 'offline'
    return 'offline' if status == 'invisible' else status if status in STATUS else 'offline'


def device_text(client_status):
    return ', '.join(f'{icon} {device_name(key)}' for key, icon in DEVICES if (client_status or {}).get(key))


def subscription_channel(guild, channel_id=None):
    """The member list Discord sends is per channel: only members who can see that channel are in it.
    channel_id set: that channel (None if it isn't there or we can't read it). Otherwise a text channel @everyone can
    read (its member list is the whole server), else any we can read."""
    if channel_id:
        channel = guild.get_channel(int(channel_id))
        me = guild.me
        try:
            ok = channel is not None and hasattr(channel, 'permissions_for') and (
                me is None or channel.permissions_for(me).read_messages)
        except Exception:
            ok = False
        return channel if ok else None
    everyone = guild.default_role
    channels = sorted(guild.text_channels, key=lambda c: c.position)
    if everyone.permissions.read_messages or everyone.permissions.administrator:
        for channel in channels:
            if channel.overwrites_for(everyone).read_messages is not False:
                return channel
    me = guild.me
    for channel in channels:
        try:
            if me is not None and channel.permissions_for(me).read_messages:
                return channel
        except Exception:
            continue
    return None


class StatusTracker:
    def __init__(self, storage, notify, guild_id, mute_reason=None, clock=timeutil.now, offline_gap_sec=1800,
                 notify_enabled=None, hold_sec=HOLD_SEC, channel_id=None):
        self.storage = storage
        self.notify = notify                          # async callable(str), the shared Notifier
        self.guild_id = int(guild_id)
        self.mute_reason = mute_reason or (lambda: None)   # presence mute: name of the watched user in voice
        self.notify_enabled = notify_enabled or (lambda: True)  # "Durum bildirimleri" switch (read on every send)
        self.hold_sec = hold_sec
        self.channel_id = channel_id       # only members who can see this channel (None = whole server)
        self._pending = {}        # user_id -> {'since': dt, 'changes': [(dt, status, client_status, user)], 'timer'}
        self._stopped = False
        self._names = {}          # user_id -> username, for the panel's online list
        self.clock = clock
        self.offline_gap_sec = offline_gap_sec
        self.self_id = None
        self.member_count = None
        self._items = []          # mirror: None (unknown) / ('group', id) / ('member', user_id)
        self._status = {}         # user_id -> status as last recorded
        self._synced = False      # first SYNC of this subscription done -> later ops are live changes
        self._last_seen = None    # unix: last moment statuses were known before this sync (heartbeat)
        self._bots = storage.bot_ids()   # in memory: bot entries UPDATE every ~50 s, don't touch the DB for them

    # ------------------------------------------------------------ subscribe
    async def subscribe(self, client, guild, last_seen_unix=None, reset=True):
        """Send op 14 for the guild. reset=True (new gateway session, on_ready): the next SYNC is recorded silently.
        reset=False (on_resumed): mirror and state are kept; if Discord answers with a SYNC, differences in it are
        handled as real changes, and if it doesn't, live ops keep working on the intact mirror."""
        channel = subscription_channel(guild, self.channel_id)
        if channel is None and self.channel_id:
            log.warning(LL('Status tracking: channel %s not found or not readable, not subscribed',
                           'Durum takibi: kanal %s bulunamadı ya da okunamıyor, abone olunamadı'), self.channel_id)
            return False
        if channel is None:
            log.warning(LL('Status tracking: no readable text channel, could not subscribe to the member list',
                           'Durum takibi: okunabilir yazı kanalı yok, üye listesine abone olunamadı'))
            return False
        self.self_id = client.user.id if client.user else None
        self.member_count = guild.member_count
        count = max(1, min(guild.member_count or 100, 100 * MAX_RANGES))
        ranges = [[i, i + 99] for i in range(0, count, 100)]
        if reset or not self._synced:
            self._items, self._synced = [], False
            self._last_seen = last_seen_unix
            self._drop_all()
        await client.ws.send_as_json({'op': 14, 'd': {
            'guild_id': str(guild.id), 'typing': True, 'activities': True, 'threads': False,
            'channels': {str(channel.id): ranges}}})
        log.info(LL('Status tracking: subscribed to the member list (%s, %d ranges)',
                    'Durum takibi: üye listesine abone olundu (%s, %d aralık)'),
                 LL('chosen channel', 'seçili kanal') if self.channel_id else LL('whole server', 'tüm sunucu'), len(ranges))
        return True

    # --------------------------------------------------------------- events
    async def handle(self, data):
        """data: the 'd' of a GUILD_MEMBER_LIST_UPDATE."""
        if str(data.get('guild_id')) != str(self.guild_id):
            return
        try:
            messages = self.apply(data)
        except Exception:
            log.exception(LL('Status update could not be processed', 'Durum güncellemesi işlenemedi'))
            return
        await self._send(messages)

    async def _send(self, messages):
        if not messages:
            return
        present = self.mute_reason()
        enabled = self.notify_enabled()
        for message in messages:
            if not enabled:
                log.info(LL('Notification (status notifications off, not sent): %s',
                             'Bildirim (durum bildirimleri kapalı, gönderilmedi): %s'), message.replace('\n', ' | '))
            elif present:
                log.info(LL('Notification (%s is in voice, not sent): %s', 'Bildirim (%s seste, gönderilmedi): %s'), present, message.replace('\n', ' | '))
            else:
                await self.notify(message)

    def apply(self, data):
        """Update the mirror and the DB synchronously (no awaits: ops of the next message must not interleave).
        Returns the notification texts."""
        now = self.clock()
        messages, removed, bots, sync_seen = [], set(), {}, None
        for op in data.get('ops') or []:
            kind = op.get('op')
            if kind == 'SYNC':
                start, end = op.get('range') or (0, -1)
                entries = [self._entry(item, bots) for item in op.get('items') or []]
                if len(self._items) < start:
                    self._items.extend([None] * (start - len(self._items)))
                self._items[start:end + 1] = entries
                if sync_seen is None:
                    sync_seen = {}
                for item in op.get('items') or []:
                    m = self._member(item)
                    if m is None or m[0].get('bot'):
                        continue
                    if self._synced:          # a later re-sync from Discord: differences are real changes
                        text = self._change(m[0], m[1], now)
                        if text:
                            messages.append(text)
                    else:
                        sync_seen[int(m[0]['id'])] = m
            elif kind in ('INSERT', 'UPDATE'):
                index, item = op.get('index', 0), op.get('item') or {}
                entry = self._entry(item, bots)
                if kind == 'INSERT':
                    self._items.insert(index, entry)
                elif index < len(self._items):
                    self._items[index] = entry
                else:
                    self._items.extend([None] * (index - len(self._items)) + [entry])
                m = self._member(item)
                if m is not None and not m[0].get('bot'):
                    user, presence = m
                    removed.discard(int(user['id']))
                    if self._synced:
                        text = self._change(user, presence, now)
                        if text:
                            messages.append(text)
                    elif sync_seen is not None:
                        sync_seen[int(user['id'])] = m
            elif kind == 'DELETE':
                index = op.get('index', 0)
                if index < len(self._items):
                    entry = self._items.pop(index)
                    if entry and entry[0] == 'member':
                        removed.add(entry[1])
            elif kind == 'INVALIDATE':
                start, end = op.get('range') or (0, -1)
                for i in range(start, min(end + 1, len(self._items))):
                    self._items[i] = None
        if 'member_count' in data:
            self.member_count = data['member_count']

        new_bots = {uid: name for uid, name in bots.items() if uid not in self._bots}
        if new_bots:
            self.storage.add_bots(new_bots, now)
            self._bots.update(new_bots)
            dropped = self.storage.drop_open_sessions(new_bots)
            log.info(LL('Bot accounts: %d new, %d open records deleted', 'Bot hesapları: %d yeni, %d açık kayıt silindi'), len(new_bots), dropped)
        if sync_seen is not None and not self._synced:
            self._sync(sync_seen, now)
        elif self._synced:
            listed = {e[1] for e in self._items if e and e[0] == 'member'}
            for user_id in removed - listed:
                self._gone(user_id, now)
        return messages

    # -------------------------------------------------------------- helpers
    @staticmethod
    def _member(item):
        m = (item or {}).get('member')
        if not m or not m.get('user') or 'id' not in m['user']:
            return None
        return m['user'], (m.get('presence') or {})

    def _entry(self, item, bots):
        if (item or {}).get('group'):
            return ('group', item['group'].get('id'))
        m = self._member(item)
        if m is None:
            return None
        user_id = int(m[0]['id'])
        if m[0].get('bot'):
            bots[user_id] = m[0].get('username')
        return ('member', user_id)

    def _skip(self, user_id):
        return user_id == self.self_id

    def _sync(self, seen, now):
        """First list after subscribing: bring the DB in line, no messages (like VoiceTracker.reconcile)."""
        st = self.storage
        last = self._last_seen
        carry_over = last is not None and now.timestamp() - last <= self.offline_gap_sec
        end_at = timeutil.from_unix(last) if last else now
        kept = changed = opened = closed = 0
        for row in st.open_presences():
            if row['user_id'] not in seen or self._skip(row['user_id']):
                st.close_presence(row['id'], now if carry_over else end_at, 'not_listed')
                closed += 1
        self._status = {}
        self._drop_all()
        for user_id, (user, presence) in seen.items():
            if self._skip(user_id):
                continue
            status = _status(presence)
            self._status[user_id] = status
            self._upsert(user, now)
            row = st.get_open_presence(user_id)
            if row is not None and row['status'] == status and carry_over:
                kept += 1
                continue
            if row is not None:
                st.close_presence(row['id'], end_at if not carry_over else now, 'bot_offline' if not carry_over else 'change')
                changed += 1
            st.open_presence(user_id, user.get('username'), status, presence.get('client_status'), now, estimated=True)
            opened += 1
        self._synced = True
        listed = len([e for e in self._items if e and e[0] == 'member'])
        detail = {'listed': listed, 'kept': kept, 'changed': changed, 'opened': opened, 'closed': closed,
                  'member_count': self.member_count}
        st.log_event(now, 'status_sync', detail=detail)
        log.info(LL('Status sync: %s', 'Durum senkronu: %s'), detail)
        if self.member_count and listed < self.member_count and not self.channel_id:   # a chosen channel lists fewer
            log.warning(LL('Status tracking: %d members listed, %d on the server', 'Durum takibi: listede %d üye var, sunucuda %d'), listed, self.member_count)

    def _upsert(self, user, now):
        name = user.get('username') or str(user['id'])
        self._names[int(user['id'])] = name
        self.storage.upsert_user(int(user['id']), name, user.get('global_name') or name, now)

    def _change(self, user, presence, now):
        """A live status from the list. Returns a message to send now, or None (no change / held)."""
        user_id = int(user['id'])
        if self._skip(user_id):
            return None
        status = _status(presence)
        client_status = presence.get('client_status') or {}
        committed = self._status.get(user_id)
        pend = self._pending.get(user_id)
        if pend is not None:
            if status == committed:                       # back within the hold time: never happened
                self._drop(user_id)
                log.info(LL('Status: %s came back within %d s (%s), not recorded', 'Durum: %s %d sn içinde geri döndü (%s), kaydedilmedi'), user.get('username'),
                         int((now - pend['since']).total_seconds()), status)
                return None
            if status in AWAY:                            # idle <-> offline while held: keep holding
                if status != pend['changes'][-1][1]:
                    pend['changes'].append((now, status, client_status, user))
                return None
            self._drop(user_id)                           # e.g. idle -> dnd: the old status lasted until now
            return self._commit(user, status, client_status, now)
        if status == committed:
            return None
        if status in AWAY and committed is not None and self.hold_sec > 0:
            self._pending[user_id] = {'since': now, 'changes': [(now, status, client_status, user)],
                                      'timer': self._arm()}
            return None
        return self._commit(user, status, client_status, now)

    def _commit(self, user, status, client_status, at, delayed=False):
        """Write the change at time `at` (close the open row, open a new one, event). Returns the message."""
        user_id = int(user['id'])
        st = self.storage
        previous = self._status.get(user_id)
        self._status[user_id] = status
        self._upsert(user, at)
        name = user.get('username') or str(user_id)
        row = st.get_open_presence(user_id)
        prev_sec, prev_est = None, False
        if row is not None:
            prev_sec = st.close_presence(row['id'], at, 'change')
            prev_est = bool(row['start_estimated'])
            previous = previous or row['status']
        st.open_presence(user_id, name, status, client_status, at)
        detail = {'from': previous, 'to': status, 'client_status': client_status or None}
        if prev_sec is not None:
            detail.update(previous_sec=int(round(prev_sec)), previous_estimated=prev_est)
        if delayed:
            detail['held_sec'] = int((self.clock() - at).total_seconds())
        st.log_event(at, 'status_change', user_id, name, detail=detail)
        return self.message(name, previous, status, client_status, prev_sec, prev_est,
                            at=at if delayed else None)

    # ---- hold for idle / offline ----
    def _arm(self):
        try:
            loop = asyncio.get_event_loop()
            return loop.call_later(self.hold_sec + 1, lambda: loop.create_task(self._flush_task()))
        except Exception:
            return None

    def stop(self):
        """Client closing: the loop is reused by the next client, so cancel held changes and their timers;
        a flush already scheduled sees _stopped and does nothing."""
        self._stopped = True
        self._drop_all()

    async def _flush_task(self):
        if self._stopped:
            return
        try:
            messages = self.flush_due(self.clock())
        except Exception:
            log.exception(LL('Held status changes could not be written', 'Bekleyen durum değişiklikleri yazılamadı'))
            return
        await self._send(messages)

    def flush_due(self, now):
        """Write the held changes that have been away for hold_sec. Returns the messages (one per user)."""
        messages = []
        for user_id, pend in list(self._pending.items()):
            if (now - pend['since']).total_seconds() < self.hold_sec:
                continue
            self._drop(user_id)
            texts = [self._commit(user, status, cs, at, delayed=True) for at, status, cs, user in pend['changes']]
            messages.append('\n'.join(texts))
        return messages

    def _shown(self, user_id):
        """Status for the panel: the latest one, held (not yet recorded) changes included."""
        pend = self._pending.get(user_id)
        return pend['changes'][-1][1] if pend is not None else self._status.get(user_id)

    def status_of(self, user_id):
        """Current status for the panel (online/idle/dnd/offline, held changes included) or None if not tracked
        (bot, self, not in the list)."""
        return self._shown(int(user_id))

    def _drop(self, user_id):
        pend = self._pending.pop(user_id, None)
        if pend is not None and pend.get('timer') is not None:
            pend['timer'].cancel()

    def _drop_all(self):
        for user_id in list(self._pending):
            self._drop(user_id)

    def online_summary(self):
        """{'total', 'online', 'idle', 'dnd', 'people': [{'name', 'status'}]} from the current statuses (held
        changes included, the panel doesn't wait), bots and this account excluded; people sorted online, dnd, idle,
        then by name. None before the first sync."""
        if not self._status:
            return None
        shown = {uid: self._shown(uid) for uid in self._status}
        c = collections.Counter(shown.values())
        order = {'online': 0, 'dnd': 1, 'idle': 2}
        people = sorted(({'name': self._names.get(uid, str(uid)), 'status': status}
                         for uid, status in shown.items() if status in order),
                        key=lambda p: (order[p['status']], p['name'].casefold()))
        return {'online': c['online'], 'idle': c['idle'], 'dnd': c['dnd'],
                'total': c['online'] + c['idle'] + c['dnd'], 'people': people}

    def _gone(self, user_id, now):
        """Dropped from the list without coming back (left the server / lost access): close the open row."""
        self._drop(user_id)
        self._status.pop(user_id, None)
        row = self.storage.get_open_presence(user_id)
        if row is not None:
            self.storage.close_presence(row['id'], now, 'not_listed')
            self.storage.log_event(now, 'status_unlisted', user_id, row['user_name'])

    @staticmethod
    def message(name, previous, status, client_status, prev_sec, prev_est, at=None):
        icon, text = STATUS[status], status_text(status)[0]
        when = f" ({timeutil.local(at).strftime('%H:%M')})" if at is not None else ''   # held up to 5 min
        lines = [f"{icon} {name} {text}{when}."]
        extra = []
        devices = device_text(client_status) if status != 'offline' else ''
        if devices:
            extra.append(devices)
        if previous in STATUS and prev_sec is not None:
            dur, past = timeutil.format_duration(prev_sec), status_text(previous)[1]
            extra.append(f"{TIME} " + T(f"{past} for {'at least ' if prev_est else ''}{dur}.",
                                         f"{'en az ' if prev_est else ''}{dur} {past}."))
        if extra:
            lines.append(' · '.join(extra))
        return '\n'.join(lines)
