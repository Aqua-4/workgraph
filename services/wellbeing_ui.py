from __future__ import annotations

import queue
from collections.abc import Callable
from queue import Queue

from services.wellbeing import WellbeingPrompt, WellbeingSettings

SNOOZE_INTERVALS = (5, 10, 20, 30)
WellbeingActionValue = str | int | tuple[str, int] | None


class TkWellbeingUI:
    def __init__(
        self,
        root,
        action_queue: Queue[tuple[str, WellbeingActionValue]],
        settings: WellbeingSettings,
        workout_records: Callable[[], dict[str, dict[str, int]]] | None = None,
    ) -> None:
        import tkinter as tk
        from tkinter import ttk

        self.root = root
        self.action_queue = action_queue
        self.settings = settings
        self.workout_records = workout_records or (lambda: {})
        self._tk = tk
        self._ttk = ttk
        self._windows: dict[str, object] = {}
        self._selected_exercises: dict[str, object] = {}
        self._workout_amount = None
        self._workout_error = None

    def show_greeting(
        self, hour: int, statuses: Callable[[], list[tuple[str, str]]] | None = None
    ) -> None:
        if 5 <= hour < 12:
            greeting = "Good morning"
        elif 12 <= hour < 17:
            greeting = "Good afternoon"
        else:
            greeting = "Good evening"

        window = self._tk.Toplevel(self.root)
        window.title("WorkGraph")
        window.resizable(False, False)
        frame = self._ttk.Frame(window, padding=18)
        frame.grid(sticky="nsew")
        self._ttk.Label(
            frame, text=f"{greeting}!", font=("TkDefaultFont", 15, "bold")
        ).grid(row=0, column=0, sticky="w", pady=(0, 8))
        self._ttk.Label(frame, text="WorkGraph collector is running.").grid(
            row=1, column=0, sticky="w", pady=(0, 12)
        )
        rows = {}
        initial_statuses = statuses() if statuses else []
        for row, (name, status) in enumerate(initial_statuses, start=2):
            name_label = self._ttk.Label(frame)
            name_label.grid(row=row, column=0, sticky="w", padx=(0, 20), pady=2)
            status_label = self._ttk.Label(frame)
            status_label.grid(row=row, column=1, sticky="w", pady=2)
            rows[name] = (name_label, status_label)

        def refresh_statuses() -> None:
            if statuses is None:
                return
            for name, status in statuses():
                if name not in rows:
                    continue
                marker = (
                    "\u2713"
                    if status in {"Running", "Enabled", "Process running", "Completed"}
                    else "\u2717"
                )
                rows[name][0].configure(text=f"{marker}  {name}")
                rows[name][1].configure(text=status)
            window.after(5000, refresh_statuses)

        if statuses:
            refresh_statuses()
        self._ttk.Button(frame, text="Dismiss", command=window.destroy).grid(
            row=2 + len(initial_statuses), column=1, sticky="e", pady=(12, 0)
        )
        window.lift()

    def show(self, prompt: WellbeingPrompt) -> None:
        if prompt.kind in self._windows:
            return

        window = self._tk.Toplevel(self.root)
        window.title(prompt.title)
        window.resizable(False, False)
        window.protocol("WM_DELETE_WINDOW", self._ignore_close)
        window.bind("<Escape>", self._ignore_close)
        self._windows[prompt.kind] = window

        frame = self._ttk.Frame(window, padding=18)
        frame.grid(sticky="nsew")
        self._ttk.Label(
            frame,
            text=prompt.title,
            font=("TkDefaultFont", 15, "bold"),
        ).grid(row=0, column=0, sticky="w", pady=(0, 8))
        self._ttk.Label(
            frame,
            text=prompt.message,
            wraplength=360,
            justify="left",
        ).grid(row=1, column=0, sticky="w", pady=(0, 12))

        if prompt.kind == "break":
            self._button_row(
                frame,
                (("Break taken", "break_taken"),),
                row=2,
            )
        elif prompt.kind == "idle":
            self._button_row(
                frame,
                (
                    ("Taking a break", "idle_break"),
                    ("Still working", "idle_working"),
                ),
                row=2,
            )
        elif prompt.kind == "workout":
            selected_exercise = self._tk.StringVar(
                value=prompt.exercises[0].name if prompt.exercises else ""
            )
            self._selected_exercises[prompt.kind] = selected_exercise
            exercises = {exercise.name: exercise for exercise in prompt.exercises}
            records = self.workout_records()
            exercise_selector = self._ttk.Combobox(
                frame,
                textvariable=selected_exercise,
                values=tuple(exercises),
                state="readonly",
                width=30,
            )
            exercise_selector.grid(row=2, column=0, sticky="ew")
            amount_frame = self._ttk.Frame(frame)
            amount_frame.grid(row=3, column=0, sticky="w", pady=(10, 0))
            self._workout_amount = self._tk.StringVar(value="")
            self._ttk.Entry(
                amount_frame, textvariable=self._workout_amount, width=8
            ).grid(row=0, column=0, sticky="w")
            unit_label = self._ttk.Label(amount_frame)
            unit_label.grid(row=0, column=1, padx=(8, 0))
            best_label = self._ttk.Label(frame)
            best_label.grid(row=4, column=0, sticky="w", pady=(8, 0))
            self._workout_error = self._tk.StringVar(value="")
            self._ttk.Label(frame, textvariable=self._workout_error).grid(
                row=5, column=0, sticky="w"
            )

            def update_exercise(*_args) -> None:
                exercise = exercises.get(selected_exercise.get())
                if exercise is None:
                    unit_label.configure(text="")
                    best_label.configure(text="")
                    return
                unit = "reps" if exercise.unit == "reps" else "seconds"
                best = records.get(exercise.name, {}).get(exercise.unit)
                unit_label.configure(text=unit)
                best_label.configure(
                    text=(
                        f"Best: {best} {unit}" if best is not None else "Best: none yet"
                    )
                )
                self._workout_amount.set("")
                self._workout_error.set("")

            exercise_selector.bind("<<ComboboxSelected>>", update_exercise)
            update_exercise()
            self._button_row(
                frame,
                (
                    ("Workout complete", "workout_complete"),
                    ("Skip for today", "workout_skip"),
                ),
                row=6,
                spaced=True,
            )
        else:
            self._button_row(
                frame,
                (("Completed", "water_complete"),),
                row=2,
            )

        snooze_row = 7 if prompt.kind == "workout" else 3
        self._snooze_row(frame, prompt.kind, row=snooze_row)

        window.update_idletasks()
        window.deiconify()
        window.lift()

    def _button_row(
        self,
        frame,
        buttons: tuple[tuple[str, str], ...],
        *,
        row: int,
        spaced: bool = False,
    ) -> None:
        button_frame = self._ttk.Frame(frame)
        button_frame.grid(row=row, column=0, sticky="e", pady=(8, 0))
        for column, (label, action) in enumerate(buttons):
            button = self._ttk.Button(
                button_frame,
                text=label,
                command=lambda selected_action=action: self._submit_action(
                    selected_action
                ),
            )
            button.grid(row=0, column=column, padx=(8 if spaced or column else 0, 0))

    def _snooze_row(self, frame, kind: str, *, row: int) -> None:
        snooze_frame = self._ttk.Frame(frame)
        snooze_frame.grid(row=row, column=0, sticky="w", pady=(8, 0))
        self._ttk.Label(snooze_frame, text="Snooze:").grid(row=0, column=0)
        for column, minutes in enumerate(SNOOZE_INTERVALS, start=1):
            self._ttk.Button(
                snooze_frame,
                text=f"+{minutes} min",
                command=lambda selected_minutes=minutes: self._submit_action(
                    f"{kind}_snooze", selected_minutes
                ),
            ).grid(row=0, column=column, padx=(8, 0))

    def _submit_action(self, action: str, snooze_minutes: int | None = None) -> bool:
        kind = action.partition("_")[0]
        selected_exercise = self._selected_exercises.get(kind)
        value: WellbeingActionValue = snooze_minutes
        if action == "workout_complete":
            exercise_name = selected_exercise.get() if selected_exercise else ""
            amount = self._workout_amount.get().strip() if self._workout_amount else ""
            if not exercise_name or not amount.isdecimal() or int(amount) <= 0:
                if self._workout_error is not None:
                    self._workout_error.set("Enter a positive whole number.")
                return False
            value = (exercise_name, int(amount))
        try:
            self.action_queue.put_nowait((action, value))
        except queue.Full:
            return False
        window = self._windows.pop(kind, None)
        if window is not None:
            window.destroy()
        self._selected_exercises.pop(kind, None)
        if kind == "workout":
            self._workout_amount = None
            self._workout_error = None
        return True

    def close(self) -> None:
        for window in self._windows.values():
            window.destroy()
        self._windows.clear()
        self._selected_exercises.clear()
        self._workout_amount = None
        self._workout_error = None

    @staticmethod
    def _ignore_close(_event=None) -> str:
        return "break"
