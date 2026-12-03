from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class WorkoutExercise(BaseModel):
    model_config = ConfigDict(frozen=True)

    name: str = Field(min_length=1)
    unit: Literal["reps", "duration_seconds"]

    @model_validator(mode="before")
    @classmethod
    def convert_legacy_exercise(cls, value):
        if not isinstance(value, dict) or "unit" in value:
            return value
        units = [key for key in ("reps", "duration_seconds") if key in value]
        if len(units) > 1:
            raise ValueError("an exercise cannot define both reps and duration_seconds")
        if not units:
            return value
        return {"name": value.get("name"), "unit": units[0]}


@dataclass(frozen=True)
class WellbeingPrompt:
    kind: Literal["break", "water", "idle", "workout"]
    title: str
    message: str
    exercises: tuple[WorkoutExercise, ...] = ()


class WellbeingSettings(BaseModel):
    model_config = ConfigDict(frozen=True)

    break_reminders_enabled: bool = False
    break_work_minutes: int = Field(default=50, gt=0)
    break_idle_minutes: int = Field(default=5, gt=0)
    break_snooze_minutes: int = Field(default=10, gt=0)
    time_announcements_enabled: bool = False
    time_announcement_interval_minutes: int = Field(default=30, ge=1, le=1440)
    time_announcement_active_only: bool = True
    time_announcement_output: Literal["speech", "chime"] = "speech"
    idle_check_enabled: bool = False
    idle_check_minutes: int = Field(default=10, ge=1, le=1440)
    idle_check_snooze_minutes: int = Field(default=5, ge=1, le=1440)
    workout_reminders_enabled: bool = False
    workout_interval_minutes: int = Field(default=90, ge=1, le=1440)
    workout_snooze_minutes: int = Field(default=15, ge=1, le=1440)
    water_reminders_enabled: bool = False
    water_interval_minutes: int = Field(default=60, ge=1, le=1440)
    water_snooze_minutes: int = Field(default=15, ge=1, le=1440)
    workout_exercises: tuple[WorkoutExercise, ...] = (
        WorkoutExercise(name="Push-ups", unit="reps"),
        WorkoutExercise(name="Squats", unit="reps"),
        WorkoutExercise(name="Jumping jacks", unit="duration_seconds"),
        WorkoutExercise(name="Gyroball wrist workout", unit="duration_seconds"),
    )
    wellbeing_start_time: time = time(9, 0)
    wellbeing_end_time: time = time(17, 0)

    @field_validator("workout_exercises", mode="before")
    @classmethod
    def convert_exercise_mapping(cls, value):
        if isinstance(value, dict):
            return tuple({"name": name, "unit": unit} for name, unit in value.items())
        return value


class WellbeingService:
    def __init__(
        self,
        settings: WellbeingSettings,
        notify: Callable[[str], None],
        speak: Callable[[str], None],
        max_sample_gap: float = 60,
        announce_time: Callable[[str], None] | None = None,
    ) -> None:
        self.settings = settings
        self.notify = notify
        self.speak = speak
        self.announce_time = announce_time or speak
        self.max_sample_gap = max_sample_gap
        self.work_seconds = 0.0
        self.next_reminder = settings.break_work_minutes * 60.0
        self._previous_break_tick: float | None = None
        self._previous_announcement_tick: float | None = None
        self._previous_wall: datetime | None = None
        self._last_announcement: tuple[object, int] | None = None
        self._suggestion_index = 0
        self._workout_deadline: float | None = None
        self._water_deadline: float | None = None
        self._idle_snoozed_until = 0.0
        self._idle_suppressed = False
        self._workout_skipped_day = None
        self._active_prompts: dict[str, WellbeingPrompt] = {}

    def take_break(self, *, reset_workout: bool = False) -> None:
        self.work_seconds = 0.0
        self.next_reminder = self.settings.break_work_minutes * 60.0
        if reset_workout:
            self._workout_deadline = None

    def snooze(self, minutes: int | None = None) -> None:
        self.next_reminder = (
            self.work_seconds
            + (minutes if minutes is not None else self.settings.break_snooze_minutes)
            * 60
        )

    @property
    def active_prompt(self) -> WellbeingPrompt | None:
        return next(iter(self._active_prompts.values()), None)

    def prompt_for_action(self, action: str) -> WellbeingPrompt | None:
        return self._active_prompts.get(action.partition("_")[0])

    def next_prompt(
        self,
        tick: float,
        now: datetime,
        idle_seconds: int,
        idle_available: bool,
    ) -> WellbeingPrompt | None:
        prompts = self.next_prompts(tick, now, idle_seconds, idle_available)
        return prompts[0] if prompts else None

    def next_prompts(
        self,
        tick: float,
        now: datetime,
        idle_seconds: int,
        idle_available: bool,
    ) -> tuple[WellbeingPrompt, ...]:

        if self.settings.workout_reminders_enabled and self._workout_deadline is None:
            self._workout_deadline = tick + self.settings.workout_interval_minutes * 60
        if self.settings.water_reminders_enabled and self._water_deadline is None:
            self._water_deadline = tick + self.settings.water_interval_minutes * 60

        if idle_seconds < self.settings.idle_check_minutes * 60:
            self._idle_suppressed = False
            self._idle_snoozed_until = 0.0
        idle_due = (
            self.settings.idle_check_enabled
            and idle_available
            and not self._idle_suppressed
            and idle_seconds >= self.settings.idle_check_minutes * 60
            and tick >= self._idle_snoozed_until
        )
        water_due = (
            self.settings.water_reminders_enabled
            and self._water_deadline is not None
            and tick >= self._water_deadline
        )
        workout_due = (
            self.settings.workout_reminders_enabled
            and self._workout_deadline is not None
            and tick >= self._workout_deadline
            and self._workout_skipped_day != self._operating_day(now)
        )
        if not self._within_hours(now.time()):
            return tuple(self._active_prompts.values())

        if water_due and "water" not in self._active_prompts:
            self._active_prompts["water"] = WellbeingPrompt(
                "water", "Stay hydrated", "Take a few sips of water."
            )
        if idle_due and "idle" not in self._active_prompts:
            minutes = max(1, idle_seconds // 60)
            self._active_prompts["idle"] = WellbeingPrompt(
                "idle",
                "Still here?",
                f"You have been inactive for {minutes} minutes.",
            )
        if workout_due and "workout" not in self._active_prompts:
            self._active_prompts["workout"] = WellbeingPrompt(
                "workout",
                "Time to move",
                "Choose a workout:",
                self.settings.workout_exercises,
            )
        return tuple(self._active_prompts.values())

    def apply_action(
        self,
        action: str,
        tick: float,
        now: datetime,
        exercise_name: str | None = None,
        snooze_minutes: int | None = None,
        workout_amount: int | None = None,
    ) -> bool:
        prompt = self.prompt_for_action(action)
        if prompt is None:
            return False
        if snooze_minutes is not None and snooze_minutes <= 0:
            return False

        if prompt.kind == "idle":
            if action in {"idle_working", "idle_snooze"}:
                self._idle_snoozed_until = (
                    tick
                    + (snooze_minutes or self.settings.idle_check_snooze_minutes) * 60
                )
            elif action == "idle_break":
                self._idle_suppressed = True
            else:
                return False
        elif prompt.kind == "workout":
            if action == "workout_complete":
                if (
                    workout_amount is None
                    or workout_amount <= 0
                    or exercise_name
                    not in {
                        exercise.name for exercise in self.settings.workout_exercises
                    }
                ):
                    return False
                self._workout_deadline = (
                    tick + self.settings.workout_interval_minutes * 60
                )
            elif action == "workout_snooze":
                self._workout_deadline = (
                    tick + (snooze_minutes or self.settings.workout_snooze_minutes) * 60
                )
            elif action == "workout_skip":
                self._workout_skipped_day = self._operating_day(now)
            else:
                return False
        elif prompt.kind == "water":
            if action == "water_complete":
                self._water_deadline = tick + self.settings.water_interval_minutes * 60
            elif action == "water_snooze":
                self._water_deadline = (
                    tick + (snooze_minutes or self.settings.water_snooze_minutes) * 60
                )
            else:
                return False
        else:
            return False

        del self._active_prompts[prompt.kind]
        return True

    def _operating_day(self, now: datetime):
        if (
            self.settings.wellbeing_start_time > self.settings.wellbeing_end_time
            and now.time() < self.settings.wellbeing_start_time
        ):
            return now.date() - timedelta(days=1)
        return now.date()

    def update(
        self,
        tick: float,
        now: datetime,
        idle_seconds: int,
        idle_available: bool,
        is_idle: bool,
        system_idle: bool = False,
    ) -> None:
        try:
            self.update_break_reminders(
                tick, idle_seconds, idle_available, is_idle, system_idle
            )
        finally:
            self.update_time_announcements(tick, now, idle_available, is_idle)

    def update_break_reminders(
        self,
        tick: float,
        idle_seconds: int,
        idle_available: bool,
        is_idle: bool,
        system_idle: bool = False,
    ) -> None:
        elapsed = (
            tick - self._previous_break_tick
            if self._previous_break_tick is not None
            else 0
        )
        timely = 0 <= elapsed <= self.max_sample_gap
        if self.settings.break_reminders_enabled and timely:
            self.work_seconds += elapsed
            if self.work_seconds >= self.next_reminder:
                suggestions = (
                    "Take a short walk or stand up for a few minutes.",
                    "Take a break and gently stretch your shoulders and neck.",
                    "Rest your eyes: look into the distance for 20 seconds.",
                )
                self.notify(suggestions[self._suggestion_index % len(suggestions)])
                self._suggestion_index += 1
                self.snooze()

        self._previous_break_tick = tick

    def update_time_announcements(
        self,
        tick: float,
        now: datetime,
        idle_available: bool,
        is_idle: bool,
    ) -> None:
        elapsed = (
            tick - self._previous_announcement_tick
            if self._previous_announcement_tick is not None
            else 0
        )
        timely = 0 <= elapsed <= self.max_sample_gap
        if (
            self.settings.time_announcements_enabled
            and self._previous_wall is not None
            and timely
            and (
                not self.settings.time_announcement_active_only
                or not idle_available
                or not is_idle
            )
            and self._within_hours(now.time())
        ):
            minutes = now.hour * 60 + now.minute
            interval = self.settings.time_announcement_interval_minutes
            slot = minutes // interval
            boundary = now.replace(
                hour=0, minute=0, second=0, microsecond=0
            ) + timedelta(minutes=slot * interval)
            key = (now.date(), slot)
            if (
                self._previous_wall < boundary <= now
                and (now - boundary).total_seconds() <= elapsed + 1
                and key != self._last_announcement
            ):
                self._last_announcement = key
                self.announce_time(now.strftime("It's %I:%M %p.").replace(" 0", " "))

        self._previous_announcement_tick = tick
        self._previous_wall = now

    def _within_hours(self, current: time) -> bool:
        start = self.settings.wellbeing_start_time
        end = self.settings.wellbeing_end_time
        if start == end:
            return True
        if start < end:
            return start <= current < end
        return current >= start or current < end
