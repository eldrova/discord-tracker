"""Voice tracking core: records every voice-state change to the DB and builds the
Telegram notification texts.

The notification decisions deliberately mirror the original bot.py (including its
early returns around the AFK channel) so message texts stay identical. Durations
now come from DB sessions instead of in-memory dicts, which is what lets them
survive restarts and be seeded at startup.
"""
import logging

import timeutil
from i18n import LL, T

log = logging.getLogger('tracker')

JOIN = "➡️"
LEAVE = "⬅️"
VOICE = "🔊"
PEOPLE = "👥"
STREAM = "🎥"
CAMERA = "📸"
TIME = "⏰"
SWITCH = "↔️"

# Voice-state flags that are recorded as events but never notified.
FLAG_EVENTS = (
    ('self_mute', 'self_mute'),
    ('self_deaf', 'self_deaf'),
    ('mute', 'server_mute'),
    ('deaf', 'server_deaf'),
)

MEDIA_KINDS = (
    # kind, VoiceState attribute, start event, end event
    ('stream', 'self_stream', 'stream_start', 'stream_end'),
    ('camera', 'self_video', 'camera_on', 'camera_off'),
)


def _cid(channel):
    return channel.id if channel is not None else None


def _humans(channel):
    return len([m for m in channel.members if not m.bot])


class VoiceTracker:
    def __init__(self, storage, notify, guild_id, banned_channel_ids, clock=timeutil.now, offline_gap_sec=1800,
                 presence_user=None):
        self.storage = storage
        self.notify = notify                     # async callable(str)
        self.guild_id = int(guild_id)
        if banned_channel_ids is None:
            banned_channel_ids = ()
        elif isinstance(banned_channel_ids, (int, str)):
            banned_channel_ids = (banned_channel_ids,)
        # "Bildirimsiz" channels: all behave like the original single AFK room
        self.banned_ids = {int(i) for i in banned_channel_ids}
        self.clock = clock
        self.offline_gap_sec = offline_gap_sec   # longer bot downtime -> don't carry sessions over
        # callable -> watched user name/ID or None. While that user is in a non-banned voice channel,
        # notifications are only logged, not sent (DB recording is unaffected).
        self.presence_user = presence_user or (lambda: None)

    def is_banned(self, channel):
        return channel is not None and channel.id in self.banned_ids

    # ------------------------------------------------------------------ events
    def is_bot(self, member_or_id):
        """Bot accounts are never recorded or notified. member.bot is reliable on voice events; at startup only a
        few members are cached, so the IDs seen as bots in the member list (bot_accounts) are checked too."""
        if getattr(member_or_id, 'bot', False):
            return True
        user_id = getattr(member_or_id, 'id', member_or_id)
        return user_id in self.storage.bot_ids()

    async def handle(self, member, before, after):
        if member.guild.id != self.guild_id or self.is_bot(member):
            return
        now = self.clock()
        self.storage.upsert_user(member.id, member.name, getattr(member, 'display_name', member.name), now)
        closed = self._record(member, before, after, now)
        messages = self._messages(member, before, after, closed)
        if not messages:
            return
        present = self.presence_mute_reason(member.guild, member, before, after)
        for message in messages:
            if present:
                log.info(LL('Notification (%s is in voice, not sent): %s', 'Bildirim (%s seste, gönderilmedi): %s'), present, message.replace(chr(10), ' | '))
                continue
            await self.notify(message)

    # ------------------------------------------------------------ presence mute
    @staticmethod
    def _norm(text):
        return str(text or '').strip().lstrip('@').casefold()

    def _matches(self, target, user_id, member, db_names):
        if target.isdigit():
            return int(target) == user_id
        names = set(db_names.get(user_id, ()))
        if member is not None:
            names.update((member.name, getattr(member, 'display_name', None)))
        return any(self._norm(n) == target for n in names if n)

    def present_user(self, guild, event_member=None, extra_channels=()):
        """Name of the watched user if they are in a non-banned voice channel right now, else None.

        Matches a numeric user ID, or a name (username or display name, case-insensitive) using the member
        cache and the users table, since this account only caches a few members."""
        target = self._norm(self.presence_user())
        if not target or guild is None:
            return None
        db_names = self.storage.user_aliases()
        for channel in guild.voice_channels:
            if self.is_banned(channel):
                continue
            for user_id in channel.voice_states:
                member = guild.get_member(user_id)
                if member is None and event_member is not None and event_member.id == user_id:
                    member = event_member
                if self._matches(target, user_id, member, db_names):
                    return member.name if member is not None else next(iter(db_names.get(user_id, ())), str(user_id))
        return None

    def presence_mute_reason(self, guild, member, before, after):
        """The watched user's own join/leave/move counts as 'in voice' if either side is a normal channel."""
        target = self._norm(self.presence_user())
        if not target:
            return None
        if self._matches(target, member.id, member, self.storage.user_aliases()):
            if any(ch is not None and not self.is_banned(ch) for ch in (before.channel, after.channel)):
                return member.name
        return self.present_user(guild, event_member=member)

    def _record(self, member, before, after, now):
        """Write events + open/close sessions. Returns {kind: closed duration seconds or None}."""
        st = self.storage
        uid, name = member.id, member.name
        b_ch, a_ch = before.channel, after.channel
        closed = {}

        if _cid(b_ch) != _cid(a_ch):
            if b_ch is not None:
                closed['voice'] = st.close_open('voice', uid, now, 'leave' if a_ch is None else 'move')
            else:
                st.close_open('voice', uid, now, 'stale')
            if a_ch is not None:
                st.open_session('voice', uid, name, a_ch, self.is_banned(a_ch), now)
            event = 'voice_join' if b_ch is None else 'voice_leave' if a_ch is None else 'voice_move'
            detail = {}
            if closed.get('voice') is not None:
                detail['previous_channel_sec'] = int(round(closed['voice']))
            if a_ch is not None:
                detail.update({flag: bool(getattr(after, flag)) for flag, _ in FLAG_EVENTS})
                detail['afk_channel'] = self.is_banned(a_ch)
            st.log_event(now, event, uid, name, channel=a_ch, from_channel=b_ch, detail=detail)

        for kind, attr, on_event, off_event in MEDIA_KINDS:
            was_on = b_ch is not None and bool(getattr(before, attr))
            is_on = a_ch is not None and bool(getattr(after, attr))
            if was_on and not is_on:
                closed[kind] = st.close_open(kind, uid, now, 'leave' if a_ch is None else 'stop')
                detail = {'duration_sec': int(round(closed[kind]))} if closed[kind] is not None else None
                st.log_event(now, off_event, uid, name, channel=a_ch or b_ch, detail=detail)
            elif is_on and not was_on:
                st.close_open(kind, uid, now, 'stale')
                st.open_session(kind, uid, name, a_ch, self.is_banned(a_ch), now)
                st.log_event(now, on_event, uid, name, channel=a_ch)

        if b_ch is not None and a_ch is not None:
            for flag, event in FLAG_EVENTS:
                if bool(getattr(before, flag)) != bool(getattr(after, flag)):
                    st.log_event(now, event + ('_on' if getattr(after, flag) else '_off'), uid, name, channel=a_ch)
        return closed

    def _messages(self, member, before, after, closed):
        """Notification texts, same decisions and wording as the original bot.py."""
        name = member.name
        b_ch, a_ch = before.channel, after.channel
        fmt = timeutil.format_duration

        def spent(sec):
            return T(f'Stayed {fmt(sec)}.', f'{fmt(sec)} geçirdi.')

        def lasted(sec):
            return T(f'Lasted {fmt(sec)}.', f'{fmt(sec)} sürdü.')
        messages = []

        # moved between two different bildirimsiz channels: nothing to announce
        banned_move = _cid(b_ch) != _cid(a_ch) and self.is_banned(b_ch) and self.is_banned(a_ch)
        if _cid(b_ch) != _cid(a_ch) and not banned_move:
            # AFK channel -> normal channel: announced as a fresh join
            if b_ch is not None and self.is_banned(b_ch) and a_ch is not None:
                messages.append(f"{JOIN} {name} {T('joined', 'katıldı')}.\n{VOICE} {a_ch.name} {PEOPLE} {_humans(a_ch)} online")
                return messages

            # Into the AFK channel: "uykuda", only when we know how long they were around
            if a_ch is not None and self.is_banned(a_ch):
                if b_ch is not None and closed.get('voice') is not None:
                    messages.append(f"{LEAVE} {name} {T('went AFK', 'uykuda')}.\n"
                                    f"{VOICE} {T(a_ch.name, 'uyuma odası')} {PEOPLE} {_humans(a_ch)} afk\n"
                                    f"{TIME} {spent(closed['voice'])}")
                return messages

            if b_ch is not None and a_ch is not None:
                message = f"{SWITCH} {name} {T('switched channels', 'kanal değiştirdi')}.\n{VOICE} {a_ch.name} {PEOPLE} {_humans(a_ch)} online"
                if closed.get('voice') is not None:
                    message += f"\n{TIME} {spent(closed['voice'])}"
                messages.append(message)
            elif b_ch is None and a_ch is not None:
                messages.append(f"{JOIN} {name} {T('joined', 'katıldı')}.\n{VOICE} {a_ch.name} {PEOPLE} {_humans(a_ch)} online")
            elif b_ch is not None and a_ch is None and not self.is_banned(b_ch):
                message = f"{LEAVE} {name} {T('left', 'ayrıldı')}.\n{VOICE} {b_ch.name} {PEOPLE} {_humans(b_ch)} online"
                if closed.get('voice') is not None:
                    message += f"\n{TIME} {spent(closed['voice'])}"
                messages.append(message)

        # Stream
        if banned_move:
            return messages
        if before.self_stream and (a_ch is None or self.is_banned(a_ch)):
            message = f"{STREAM} " + T(f"{name}'s stream ended (disconnected).",
                                       f"{name} yayını sonlandı (bağlantı kesildi).")
            if closed.get('stream') is not None:
                message += f"\n{TIME} {lasted(closed['stream'])}"
            messages.append(message)
        elif before.self_stream != after.self_stream and a_ch is not None and not self.is_banned(a_ch):
            if after.self_stream:
                messages.append(f"{STREAM} {name} {T('started streaming', 'yayın başlattı')}.")
            else:
                message = f"{STREAM} {name} {T('stopped streaming', 'yayını bitirdi')}."
                if closed.get('stream') is not None:
                    message += f"\n{TIME} {lasted(closed['stream'])}"
                messages.append(message)

        # Camera
        if before.self_video and (a_ch is None or self.is_banned(a_ch)):
            message = f"{CAMERA} " + T(f"{name}'s camera ended (disconnected).",
                                       f"{name} kamerası sonlandı (bağlantı kesildi).")
            if closed.get('camera') is not None:
                message += f"\n{TIME} {lasted(closed['camera'])}"
            messages.append(message)
        elif before.self_video != after.self_video and a_ch is not None and not self.is_banned(a_ch):
            if after.self_video:
                messages.append(f"{CAMERA} {name} {T('turned the camera on', 'kamerasını açtı')}.")
            else:
                message = f"{CAMERA} {name} {T('turned the camera off', 'kamerasını kapattı')}."
                if closed.get('camera') is not None:
                    message += f"\n{TIME} {lasted(closed['camera'])}"
                messages.append(message)
        return messages

    # --------------------------------------------------------------- startup
    @staticmethod
    def _current_states(guild):
        """{(kind, user_id): channel} for everyone in voice right now."""
        actual = {}
        for channel in guild.voice_channels:
            for user_id, state in channel.voice_states.items():
                actual[('voice', user_id)] = channel
                if state.self_stream:
                    actual[('stream', user_id)] = channel
                if state.self_video:
                    actual[('camera', user_id)] = channel
        return actual

    def reconcile(self, guild):
        """Bring DB sessions in line with who is in voice right now. Safe to call on every on_ready.

        - open session still matching reality and bot was down < offline_gap -> keep it (time carries over)
        - otherwise close it at the last heartbeat (reason bot_offline)
        - people in voice without an open session -> open one now, flagged as estimated start
        """
        st = self.storage
        now = self.clock()
        hb = st.get_state('heartbeat_unix')
        hb = float(hb) if hb else None
        carry_over = hb is not None and now.timestamp() - hb <= self.offline_gap_sec
        actual = self._current_states(guild)
        bots = st.bot_ids()
        actual = {key: ch for key, ch in actual.items() if key[1] not in bots}
        kept = closed = opened = 0

        for s in st.open_sessions():
            key = (s['kind'], s['user_id'])
            channel = actual.get(key)
            matches = channel is not None and (s['kind'] != 'voice' or channel.id == s['channel_id'])
            if matches and carry_over:
                actual.pop(key)
                kept += 1
                continue
            end_at = timeutil.from_unix(max(hb, s['started_unix'])) if hb else now
            st.close_session(s['id'], end_at, 'bot_offline')
            closed += 1

        for (kind, user_id), channel in actual.items():
            member = guild.get_member(user_id)
            if member is not None and member.bot:
                continue
            name = member.name if member else str(user_id)
            if member:
                st.upsert_user(user_id, member.name, getattr(member, 'display_name', member.name), now)
            is_afk = self.is_banned(channel)
            st.open_session(kind, user_id, name, channel, is_afk, now, estimated=True)
            opened += 1

        detail = {'kept': kept, 'closed': closed, 'opened_estimated': opened,
                  'offline_sec': int(now.timestamp() - hb) if hb else None}
        st.log_event(now, 'bot_reconcile', detail=detail)
        self.heartbeat()
        log.info('Reconcile: %s', detail)
        return detail

    def heartbeat(self):
        self.storage.set_state('heartbeat_unix', self.clock().timestamp())

    # ----------------------------------------------------------------- /kim
    def snapshot(self, guild):
        """[(channel, is_afk, [(name, voice_sec, voice_est, stream_sec|None, camera_sec|None, streaming, camera,
        user_id)])] for /kim and the tray panel."""
        now_ts = self.clock().timestamp()

        def elapsed(kind, user_id):
            s = self.storage.get_open(kind, user_id)
            if s is None:
                return None, False
            return now_ts - s['started_unix'], bool(s['start_estimated'])

        names = self.storage.user_names()
        result = []
        for channel in sorted(guild.voice_channels, key=lambda c: c.position):
            if not channel.voice_states:
                continue
            people = []
            for user_id, state in channel.voice_states.items():
                member = guild.get_member(user_id)
                name = member.name if member else names.get(user_id, str(user_id))
                voice_sec, voice_est = elapsed('voice', user_id)
                stream_sec = elapsed('stream', user_id)[0] if state.self_stream else None
                camera_sec = elapsed('camera', user_id)[0] if state.self_video else None
                people.append((name, voice_sec, voice_est, stream_sec, camera_sec, bool(state.self_stream), bool(state.self_video),
                           user_id))
            people.sort(key=lambda p: -(p[1] or 0))
            result.append((channel, self.is_banned(channel), people))
        return result
