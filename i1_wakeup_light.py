import appdaemon.plugins.hass.hassapi as hass
# datetime is imported for the type hint and %H:%M parsing only. The CLOCK is
# self.get_now(): datetime.now() is naive local time on the container, which
# is a different thing from Home Assistant's configured timezone and, across
# the autumn fold on 25 October, a different thing from real elapsed time. A
# wake-up light an hour late is not a rounding error to the person it wakes.
from datetime import datetime
import math
import time
from typing import Dict, Optional

# T-72k: the presence gate's modules. Imported defensively, unlike every other
# consumer: this app wakes a child (PROJECT_RULES §6), so a missing or stale
# shared module must degrade the notice to "send anyway", never stop the app
# from loading -- a failed import here would be a missed school morning.
try:
    import irisone_bus
    import notification_policy as policy
except ImportError:  # pragma: no cover -- exercised by test via monkeypatch
    irisone_bus = policy = None

WEEKDAYS = frozenset({"monday", "tuesday", "wednesday", "thursday",
                      "friday", "saturday", "sunday"})
TIME_FORMATS = ("%H:%M", "%H:%M:%S")


class WakeupLight(hass.Hass):
    def initialize(self):
        """Initialize the wakeup light app with configuration and scheduling"""
        # T-32 (S9-03): config errors RAISE (policy D1). The old check
        # logged ERROR and returned, leaving a loaded-but-inert app that
        # looks green in the admin console and never wakes anyone. A raise
        # is a failed app, which the watchdog reads, which reaches a phone.
        # Every rule below is preflight-proven against the live config
        # (tools/wakeup_light_preflight.py, ALL RULES PASS 2026-09-05).
        self.entity = self.args.get("entity")
        if not self.entity:
            raise ValueError("'entity' is required")
        if not self.entity_exists(self.entity):
            raise ValueError(f"entity {self.entity!r} does not exist in "
                             f"Home Assistant -- waiting will not fix it")

        mb = self.args.get("max_brightness", 254)
        if (isinstance(mb, bool) or not isinstance(mb, (int, float))
                or not 1 <= mb <= 255):
            raise ValueError(f"'max_brightness' must be a number in 1..255, "
                             f"got {mb!r}")
        self.max_brightness = mb

        self.days = self.args.get("days")
        if not isinstance(self.days, dict) or not self.days:
            raise ValueError(f"'days' must be a non-empty dict of weekday "
                             f"configs, got {self.days!r}")
        # Parse and check every day at startup, so no runtime path parses
        # config: a capital-M "Monday" used to be a silent daily no-op
        # (C10), a partial day silently mixed user values with defaults
        # into end-before-start (C8), and the parser rejected forms the
        # platform accepts while an unquoted 6:30 arrived as the int 390
        # (C9). All four are now startup raises that name the problem.
        self._weekday_times = {}
        for day, cfg in self.days.items():
            if day not in WEEKDAYS:
                raise ValueError(
                    f"day key {day!r} is not a lowercase weekday name -- "
                    f"a 'Monday' would never match strftime('%A').lower() "
                    f"and that morning would silently not exist")
            if not isinstance(cfg, dict):
                raise ValueError(f"{day}: config must be a dict, got {cfg!r}")
            if not cfg.get("active", False):
                continue
            missing = [k for k in ("start", "end", "turnoff") if k not in cfg]
            if missing:
                raise ValueError(
                    f"{day}: active day is missing {missing} -- a partially "
                    f"specified day is a config error, not something to "
                    f"fill with defaults")
            parsed = {}
            for key in ("start", "end", "turnoff"):
                parsed[key] = self._parse_time_of_day(day, key, cfg[key])
            if not (parsed["start"] < parsed["end"] < parsed["turnoff"]):
                raise ValueError(
                    f"{day}: times must satisfy start < end < turnoff, got "
                    f"{cfg['start']} / {cfg['end']} / {cfg['turnoff']} -- "
                    f"out of order, the turnoff timer is never created and "
                    f"the light burns until someone notices")
            self._weekday_times[day] = parsed
        # T-31 (S9-02): freq reaches run_every, and AD 4.5.13's scheduler
        # resolves the next period in a sync while-loop on the MAIN event
        # loop: `while aware_next <= now: aware_next += interval`. Four
        # config values make that loop never terminate and hang all of
        # AppDaemon: 0, a negative, an empty value (the key present makes
        # args.get return None, and parse_timedelta(None) is timedelta(0)),
        # and an unparseable string (also timedelta(0)). A raise here is a
        # failed app in the admin console; a hang is every app dead with
        # nothing in the log. Preflight-proven against the live config
        # (int 60): tools/wakeup_light_preflight.py, ALL RULES PASS.
        freq = self.args.get("freq", 60)
        if (isinstance(freq, bool) or not isinstance(freq, (int, float))
                or freq <= 0):
            raise ValueError(
                f"'freq' must be a number of seconds > 0, got {freq!r} "
                f"({type(freq).__name__}); an empty or unparseable value "
                f"would hang AppDaemon's scheduler, not just this app"
            )
        self.adjust_freq = freq
        # T-33 step 1 (S9-06): accept the bare name or the full entity id.
        # The code builds "calendar.<name>" itself, but the README taught
        # "calendar.your_calendar" -- following it produced
        # get_state("calendar.calendar.x") -> None -> exception permanently
        # "active" -> the light never runs, silently. The sibling
        # (i1_wakeup_music) has carried this normalisation for months; it
        # was never back-ported. A no-op for the deployed config, which
        # uses the bare name.
        cal_name = self.args.get("calendar")
        self.cal_entity = (
            None if not cal_name
            else cal_name if str(cal_name).startswith("calendar.")
            else f"calendar.{cal_name}"
        )
        # A configured-but-missing calendar entity is a config error, caught
        # here per D1 -- different in kind from an entity that exists but
        # reads unavailable at 03:30, which is handled fail-open below.
        if self.cal_entity and not self.entity_exists(self.cal_entity):
            raise ValueError(f"calendar entity {self.cal_entity!r} does not "
                             f"exist in Home Assistant")

        # T-61: a single override point for the ramp. The calendar no longer
        # gates the ramp directly -- at 03:30 it WRITES this switch, and the
        # ramp reads only the switch. That gives one thing to look at on the
        # dashboard and one thing to flip, and unlike the 03:30 cache it is
        # honoured mid-ramp (checked on every brightness tick), which is the
        # case that prompted this: a child found to be ill at 07:00, with the
        # ramp already running and the cached calendar decision unreachable.
        #
        # OPTIONAL by design. The deployed config does not carry this key, and
        # a required key would raise at initialize() and kill the alarm on the
        # deploy before the config is updated (PROJECT_RULES section 6: the
        # validator must be proven against the live config). Absent = exactly
        # today's behaviour.
        ov = self.args.get("override_switch")
        self.override_entity = (
            None if not ov
            else ov if str(ov).startswith("input_boolean.")
            else f"input_boolean.{ov}"
        )
        if self.override_entity and not self.entity_exists(self.override_entity):
            raise ValueError(
                f"override_switch entity {self.override_entity!r} does not "
                f"exist in Home Assistant")

        targets = self.args.get("notify_targets") or []
        given = [targets] if isinstance(targets, str) else targets
        self.notify_targets = [t for t in given if t and isinstance(t, str)] if isinstance(given, list) else []
        if self.notify_targets != given:  # not a reason to stop: an alarm that wakes nobody is worse
            self.log(f"notify_targets must be a list of notify services, got {targets!r}: "
                     f"only {self.notify_targets} are told", level="ERROR")
        if not self.notify_targets and (self.cal_entity or self.override_entity):
            self.log("notify_targets is not set: nobody is told when the calendar or the "
                     "override switch can't be read. The lamp wakes as usual.", level="ERROR")
        # Reuses the watchdog's channel: it is proven delivering on the
        # operator's phone, and a brand-new channel would be discarded by
        # Android until someone creates it there (the T-52 trap).
        self.notification_channel = self.args.get(
            "notification_channel", "watchdog_alerts")
        self.notification_priority = self.args.get(
            "notification_priority", "high")
        self._ambiguity_notified_on = None

        self.active_timer = None
        self.turnoff_timer = None

        # T-33 step 4 (S9-07): resolve the calendar SYNCHRONOUSLY, before the
        # first setup_day_schedule. The old code initialised the cache to
        # False and only consulted the calendar at 03:30 -- so any AD restart
        # or apps.yaml reload between 03:30 and the wake window ignored an
        # ACTIVE exception and ramped the light anyway (C2; the reload path
        # is routine, and the exception calendar was live when this ticket
        # was filed). If HA's plugin is not fully warm and the read comes
        # back unavailable, step 3's fail-open direction applies: wake.
        self.calendar_exception_cached = self._read_calendar_exception()

        self.log(f"WakeupLight started for {self.entity}")
        self.run_in(self.setup_day_schedule, 0)
        self.run_daily(self.check_calendar_exception, "03:30:00")

    def _notification_data(self):
        """Companion-app data block (T-52): a notification without a channel
        lands on the phone's disabled default channel and is discarded while
        HA reports success."""
        if not self.notification_channel:
            return {}
        return {"channel": self.notification_channel,
                "priority": self.notification_priority, "ttl": 0}

    def _read_calendar_exception(self):
        """True only when the calendar literally reads 'on'.

        Failure direction DECIDED BY OWNER 2026-08-30: WAKE ANYWAY, AND
        NOTIFY. 'unavailable'/'unknown'/''/None all mean "we cannot know" --
        and a spurious wake-up on a holiday is recoverable where a missed
        school morning is not. The old `!= "off"` treated every one of those
        as an active exception and silently skipped the day (C3), with one
        INFO line as the only trace; that is why the notification is part of
        the owner's decision, not an optional extra.
        """
        if not self.cal_entity:
            return False
        state = self.get_state(self.cal_entity)
        if state == "on":
            return True
        if state != "off":
            self._ambiguous("calendar", self.cal_entity, state)
        return False

    def _override_allows_ramp(self):
        """False ONLY when the override switch literally reads 'off'.

        Same failure direction as the calendar, and for the same owner
        decision of 2026-08-30: anything we cannot read means WAKE, AND
        NOTIFY. A switch that is unavailable must not silently cancel a
        school morning -- that is precisely the C3 failure this app already
        carries a notification for.
        """
        if not self.override_entity:
            return True
        state = self.get_state(self.override_entity)
        if state == "off":
            return False
        if state != "on":
            self._ambiguous("override", self.override_entity, state)
        return True

    def _is_wake_day(self, now=None) -> bool:
        """True when today's day config is active -- a ramp is due today."""
        now = now or self.get_now()
        return bool(self.days.get(now.strftime("%A").lower(), {}).get("active", False))

    def _ambiguous(self, what, entity, state):
        """An unreadable calendar/override: WARNING + notice, on wake days only.

        T-77 (owner, 2026-10-29): "the waking-anyway when calendar is
        unreachable should only be true for weekdays!" The wake itself already
        obeys this -- get_today_schedule() returns None on an inactive day --
        but the 03:30 read ran every day and announced a wake-up on Saturday
        and Sunday that never happens. Return values are unchanged: the
        fail-open direction of 2026-08-30 is untouched.
        """
        if not self._is_wake_day():
            self.log(f"{what} {entity} reads {state!r} -- not a wake day, "
                     f"nothing to do", level="DEBUG")
            return
        self.log(
            f"{what} {entity} reads {state!r} -- ambiguous, proceeding WITH "
            f"the wake-up (owner decision 2026-08-30) and notifying",
            level="WARNING",
        )
        self._notify_ambiguity(entity, state)

    def _notify_ambiguity(self, entity, state):
        """Tell a human the same morning; at most once per day.

        URGENT (owner, IQ-24 2026-10-29): a broken calendar matters for
        tomorrow's school morning wherever you are. The gate never drops it;
        it is called so the class is stated (IQ-12) and counted (IQ-28), and
        any failure in it degrades to sending.
        """
        today = self.get_now().date()
        if self._ambiguity_notified_on == today:
            return
        self._ambiguity_notified_on = today
        for target in self.notify_targets:
            self._gate_urgent(target)
            try:
                self.call_service(
                    f"notify/{target}",
                    title=f"Vaknalampan: {'kalendern' if entity == self.cal_entity else 'knappen'} gick inte att läsa",
                    message=(
                        f"{entity} är {state!r}. Lampan kör ändå "
                        f"(hellre en väckning för mycket än en missad "
                        f"skolmorgon)."),
                    data=self._notification_data(),
                )
            except Exception as e:
                self.log(f"ambiguity notification to {target} failed: {e}",
                         level="ERROR")

    def _gate_urgent(self, target):
        """State URGENT and count it. Never raises: this app must not fail here."""
        try:
            in_home, _ = irisone_bus.presence_for_target(
                self.get_state(irisone_bus.DOMAIN), target, time.time())
            _, reason = policy.should_notify(policy.URGENT, in_home)
            self.fire_event(irisone_bus.GATE_EVENT, **irisone_bus.gate_event(
                self.name, "calendar_ambiguous", target, policy.URGENT, True, reason))
        except Exception as e:
            self.log(f"[presence] gate/counter unavailable, sending anyway: {e}",
                     level="WARNING")

    def check_calendar_exception(self, kwargs):
        """At 03:30, turn the calendar's answer into the override switch.

        T-61: the calendar drives the switch; the ramp reads the switch. The
        cache is still maintained so the app behaves exactly as before when
        no override_switch is configured.
        """
        self.calendar_exception_cached = self._read_calendar_exception()
        if self.calendar_exception_cached:
            self.log("Calendar exception active")
        self._push_calendar_to_override()
        self.setup_day_schedule()

    def _push_calendar_to_override(self):
        """Set the override switch from the calendar. No-op without one."""
        if not self.override_entity:
            return
        service = ("input_boolean/turn_off" if self.calendar_exception_cached
                   else "input_boolean/turn_on")
        try:
            self.call_service(service, entity_id=self.override_entity)
            self.log(
                f"{self.override_entity} -> "
                f"{'off' if self.calendar_exception_cached else 'on'} "
                f"from {self.cal_entity}")
        except Exception as e:
            # Fail-open: leaving the switch as-is wakes the child, which is
            # the owner's chosen direction over a missed school morning.
            self.log(f"could not set {self.override_entity}: {e}",
                     level="ERROR")

    @staticmethod
    def _parse_time_of_day(day, key, value):
        """A str in %H:%M or %H:%M:%S -> datetime.time, or a raise that
        names the trap. Non-str is rejected explicitly: unquoted YAML
        `start: 6:30` arrives as the int 390 (PyYAML 1.1 sexagesimal).
        Same rule as tools/wakeup_light_preflight.py -- change both."""
        if not isinstance(value, str):
            raise ValueError(
                f"{day}: {key} must be a quoted string like \"6:30\", got "
                f"{value!r} ({type(value).__name__}) -- an unquoted 6:30 in "
                f"YAML is the integer 390")
        for fmt in TIME_FORMATS:
            try:
                return datetime.strptime(value, fmt).time()  # noqa: DTZ007 -- time of day, no zone
            except ValueError:
                continue
        raise ValueError(f"{day}: {key} must be HH:MM or HH:MM:SS, got "
                         f"{value!r}")

    @staticmethod
    def _seconds_between(later: datetime, earlier: datetime) -> float:
        """Real elapsed seconds, via epoch. NOT `later - earlier`.

        Python does NAIVE subtraction when both operands carry the same tzinfo
        object: "the common tzinfo attribute is ignored". Every datetime here
        descends from one `self.get_now()` by `.replace()`, so they all share a
        tzinfo and `later - earlier` returns the WALL-CLOCK difference.

        On 2026-10-25 the clock goes back at 03:00. From 01:00 to 07:20 local
        is 6h20m on the wall and 7h20m in reality -- 22800s against 26400s.
        `run_in()` takes real seconds, so the naive form schedules the wake-up
        light an hour early on that night. Making the datetimes aware does not
        fix it on its own; computing in epoch seconds does.
        """
        return later.timestamp() - earlier.timestamp()

    def get_today_schedule(self, now: datetime = None) -> Optional[Dict]:
        """Get today's schedule times as datetime objects.

        `now` must be timezone-aware. Every caller passes `self.get_now()`,
        AppDaemon's own clock, so the times derived here by `.replace()` are
        aware too and the arithmetic downstream stays consistent.
        """
        if now is None:
            now = self.get_now()

        dayname = now.strftime("%A").lower()
        day_config = self.days.get(dayname, {})

        if not day_config.get("active", False):
            return None

        # Times were parsed and ordered at startup (T-32); nothing here
        # can fail at 06:30 on a school morning any more.
        parsed = self._weekday_times[dayname]
        return {key: now.replace(hour=t.hour, minute=t.minute,
                                 second=t.second, microsecond=0)
                for key, t in parsed.items()}

    def setup_day_schedule(self, kwargs=None):
        """Setup the schedule for the current day"""
        # Cancel existing timers
        # silent=True (T-34): a non-repeating handle is popped when it
        # fires, so cancelling it afterwards is routine -- the un-silenced
        # WARNING appeared every morning and trained the operator to
        # ignore the one log where real failures surface.
        for timer in [self.active_timer, self.turnoff_timer]:
            if timer:
                self.cancel_timer(timer, silent=True)
        self.active_timer = self.turnoff_timer = None

        # With an override switch configured it is the single gate; the
        # calendar reaches the ramp only through it (set at 03:30).
        if self.override_entity:
            if not self._override_allows_ramp():
                self.log(f"{self.override_entity} is off -- no ramp today")
                return
        elif self.calendar_exception_cached:
            return

        now = self.get_now()
        schedule = self.get_today_schedule(now)
        if not schedule:
            return

        start_time, end_time, turnoff_time = schedule['start'], schedule['end'], schedule['turnoff']

        if self._seconds_between(turnoff_time, now) <= 0:
            self._catch_up_turnoff(turnoff_time, now)
            return
        elif self._seconds_between(start_time, now) > 0:
            delay = self._seconds_between(start_time, now)
            self.log(f"Scheduling start in {delay:.0f} seconds")
            self.active_timer = self.run_in(self.start_brightness_cycle, delay, schedule=schedule)
        elif self._seconds_between(end_time, now) >= 0:
            self.log("Starting brightness cycle")
            self.start_brightness_cycle(schedule=schedule)
        else:
            delay = self._seconds_between(turnoff_time, now)
            self.turnoff_timer = self.run_in(self.turn_off_light, delay)

    def start_brightness_cycle(self, kwargs=None, schedule=None):
        """Start the brightness adjustment cycle.

        The schedule pinned at scheduling time is preferred over a recompute
        at fire time -- a recompute is the one place a ramp scheduled late
        in the evening could select a DIFFERENT day's configuration.
        """
        # C6 (T-36): when this fires via run_in(..., schedule=schedule), AD
        # 4.5.13 folds the partial's keywords into the single positional
        # dict (utils.py:1244-1255 has_expanded_kwargs is False without
        # **kwargs; threads.py:1074-1083 does the folding), so the pinned
        # schedule arrives INSIDE `kwargs` and the named parameter stays
        # None. Read it out of the collapsed dict; do not "fix" this back
        # to trusting the parameter.
        if schedule is None:
            schedule = (kwargs or {}).get("schedule")
            if schedule is not None:
                self.log("Using schedule pinned at scheduling time", level="DEBUG")
        if schedule is None:
            self.log("No pinned schedule; recomputing for today", level="DEBUG")
            schedule = self.get_today_schedule()
            if not schedule:
                return

        # Re-read at fire time, not just at scheduling time: the switch may
        # have been flipped in the hours between.
        if not self._override_allows_ramp():
            self.log(f"{self.override_entity} is off at cycle start -- "
                     f"turning {self.entity} off instead of ramping")
            self.turn_off_light()
            return

        start_time, end_time, turnoff_time = schedule['start'], schedule['end'], schedule['turnoff']
        ramp_duration = self._seconds_between(end_time, start_time)

        if ramp_duration <= 0:
            self.log("Error: Invalid ramp duration", level="ERROR")
            return

        # C7 failsafe (T-32), checked BEFORE the ramp starts: if the
        # turnoff is already past when we get here (an app reload between
        # end and turnoff, or clock skew), starting a ramp with no turnoff
        # timer leaves the light burning until someone notices. Turn it
        # off now, loudly, instead.
        turnoff_delay = self._seconds_between(turnoff_time, self.get_now())
        if turnoff_delay <= 0:
            self.log(
                f"turnoff {turnoff_time.strftime('%H:%M')} is already past "
                f"at cycle start -- not ramping, turning {self.entity} off "
                f"now rather than leaving it lit with no turnoff timer",
                level="ERROR",
            )
            self.turn_off_light()
            return

        # "immediate" (T-35): with "now" the first fire lands at
        # now + freq, so the lamp sat dark for the first minute of a ramp
        # the README says starts at `start`.
        self.active_timer = self.run_every(
            self.adjust_brightness, "immediate", self.adjust_freq,
            ramp_duration=ramp_duration, start_time=start_time, end_time=end_time
        )
        self.turnoff_timer = self.run_in(self.turn_off_light, turnoff_delay)

    def adjust_brightness(self, kwargs):
        """Adjust brightness based on time progression.

        T-61: the override is checked on every tick. Flipping the switch off
        mid-ramp turns the lamp off within one `freq` interval -- the whole
        point of the feature, and the thing the 03:30 calendar cache could
        not do.
        """
        if not self._override_allows_ramp():
            self.log(f"{self.override_entity} switched off mid-ramp -- "
                     f"turning {self.entity} off")
            self.turn_off_light()
            return

        ramp_duration = kwargs['ramp_duration']
        start_time = kwargs['start_time']
        end_time = kwargs['end_time']

        now = self.get_now()
        elapsed = self._seconds_between(now, start_time)

        if self._seconds_between(end_time, now) <= 0:
            # Final tick (T-35): the loop used to cancel itself here WITHOUT
            # a last turn_on, so the ramp topped out one interval short --
            # 238 of 255 on the live schedule, every morning, and the top
            # of the range had never actually been exercised. Command full
            # brightness before stopping. (brightness=255 verified against
            # a ZHA lamp 2026-09-05: the service accepts it and the lamp
            # clamps to its ZigBee ceiling of 254 -- no error.)
            self.turn_on(self.entity, brightness=self.max_brightness)
            if self.active_timer:
                self.cancel_timer(self.active_timer, silent=True)
                self.active_timer = None
            return

        brightness = (
            0 if elapsed <= 0 else
            self.max_brightness if elapsed >= ramp_duration else
            math.ceil(self.max_brightness * (elapsed / ramp_duration))
        )

        self.turn_on(self.entity, brightness=brightness)

    # H-76: how long after turnoff a still-lit lamp counts as a missed turnoff.
    CATCH_UP_S = 30 * 60

    def _catch_up_turnoff(self, turnoff_time: datetime, now: datetime):
        """Turn the lamp off if its turnoff fell inside a restart (H-76).

        2026-12-11 the 07:20 turnoff fell inside an HA restart; initialize()
        at 07:21:52 saw turnoff already past and did nothing, and the lamp
        burned until 18:50. Within CATCH_UP_S after turnoff, a lit lamp is the
        ramp's leftover, not someone's choice, so it is turned off. Later than
        that it is left alone: someone may have switched it on. The lamp's own
        last_changed cannot decide it, because an HA restart resets it.
        """
        late = self._seconds_between(now, turnoff_time)
        if late > self.CATCH_UP_S:
            return
        if self.get_state(self.entity) != "on":
            return
        self.log(f"[H-76] turnoff {turnoff_time.strftime('%H:%M')} was missed "
                 f"({late:.0f} s ago, likely a restart) and the lamp is on: "
                 f"turning it off now", level="WARNING")
        self.turn_off_light()

    def turn_off_light(self, kwargs=None):
        """Turn off the light and cleanup"""
        self.log("Light turned off")
        self.turn_off(self.entity)
        for timer in [self.active_timer, self.turnoff_timer]:
            if timer:
                self.cancel_timer(timer, silent=True)
        self.active_timer = self.turnoff_timer = None


