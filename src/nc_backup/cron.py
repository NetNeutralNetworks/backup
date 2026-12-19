"""Cron for the web UI, read as schedules and rotation run it (croniter):
checks, run times and plain-English labels."""

from __future__ import annotations

import datetime
from dataclasses import dataclass
from typing import Literal

from croniter import croniter
from pydantic import BaseModel, Field, ValidationError

from .config import validate_cron, validate_schedule

DAYS = ("Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat")
MONTHS = (
    "",
    "Jan",
    "Feb",
    "Mar",
    "Apr",
    "May",
    "Jun",
    "Jul",
    "Aug",
    "Sep",
    "Oct",
    "Nov",
    "Dec",
)


MAX_EXPR = 1024  # longer than any expression that repeats nothing


class CronItem(BaseModel):
    expr: str = Field(max_length=MAX_EXPR)
    kind: Literal["schedule", "rotation"] | None = None  # None: either
    after: datetime.datetime | None = None  # run times after this, else now
    count: int = Field(default=3, ge=0, le=10)
    prev: bool = False  # also the last run at or before now


class CronRequest(BaseModel):
    items: list = Field(max_length=500)  # each a CronItem, checked on its own


def preview(raw: object, now: datetime.datetime | None = None) -> dict:
    """{error} or {short, description, next, [prev], picker} for one item. A bad
    item is its own error, never the batch's."""
    now = now or datetime.datetime.now(datetime.UTC)
    try:
        item = CronItem.model_validate(raw)
    except ValidationError as exc:
        return {"error": "; ".join(e["msg"] for e in exc.errors())}
    try:
        validate_cron(item.expr)
        if item.kind == "schedule":
            validate_schedule(item.expr)
        after = item.after or now
        if after.tzinfo is None:
            after = after.replace(tzinfo=datetime.UTC)
        it = croniter(item.expr, after.astimezone(datetime.UTC))
        f = _Fields.read(item.expr)
        out = {
            "short": f.short() if f else item.expr,
            "description": f.describe() if f else item.expr,
            "next": [
                it.get_next(datetime.datetime).isoformat() for _ in range(item.count)
            ],
            "picker": f.picker() if f else None,
        }
        if item.prev:
            prev = croniter(item.expr, now).get_prev(datetime.datetime)
            out["prev"] = prev.isoformat()
    except ValueError as exc:  # croniter's too: it found no such run
        return {"error": str(exc)}
    return out


def _ordinal(n: int | str) -> str:
    if n == "l":
        return "last"
    n = int(n)
    suffix = (
        "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    )
    return f"{n}{suffix}"


@dataclass
class _Fields:
    """A five-field expression as croniter expands it; None is `*`."""

    minute: list[int] | None
    hour: list[int] | None
    dom: list[int | str] | None  # "l": the last day
    month: list[int] | None
    dow: list[int] | None  # with `nth`: its weekdays
    nth: dict[int, set]  # weekday → which in the month (1-5, "l")

    @classmethod
    def read(cls, expr: str) -> _Fields | None:
        """None when the labels can't say it (seconds, W)."""
        if len(expr.split()) != 5 or "w" in expr.split()[2].lower():
            return None
        c = croniter(expr)
        order = {"key": lambda v: (isinstance(v, str), v)}  # numbers, then "l"
        star = [None if f == ["*"] else sorted(f, **order) for f in c.expanded]
        nth = c.nth_weekday_of_month
        star[4] = sorted(nth) or star[4]  # `0-6#1` expands to `*`
        return cls(*star, nth=nth)

    def _nth_days(self) -> str:
        return ", ".join(
            f"{_ordinal(n)} {DAYS[d]}"
            for d, ns in sorted(self.nth.items())
            for n in sorted(ns, key=str)
        )

    def _months(self) -> str:
        return ", ".join(MONTHS[m] for m in self.month or ())

    def describe(self) -> str:
        hours, minutes = self.hour or [], self.minute or []
        if self.minute is None and self.hour is None:
            time = "every minute"
        elif self.minute is None:
            time = f"every minute during {', '.join(f'{h:02}:xx' for h in hours)} UTC"
        elif self.hour is None:
            time = f"at minute {', '.join(map(str, minutes))} of every hour"
        elif len(hours) * len(minutes) <= 4:
            times = ", ".join(f"{h:02}:{m:02}" for h in hours for m in minutes)
            time = f"at {times} UTC"
        else:
            time = (
                f"at minutes {','.join(map(str, minutes))} "
                f"past hours {','.join(map(str, hours))} UTC"
            )
        days = []
        if self.dom is not None:
            nums = ", ".join(str(d) for d in self.dom if d != "l")
            which = [f"day {nums}"] if nums else []
            which += ["the last day"] if "l" in self.dom else []
            days.append(f"on {' and '.join(which)} of the month")
        if self.dow is not None:
            which = (
                f"the {self._nth_days()}"
                if self.nth
                else ", ".join(DAYS[d] for d in self.dow)
            )
            days.append(f"on {which}")
        if self.month is not None:
            days.append(f"in {self._months()}")
        return f"{time}, {', '.join(days) if days else 'every day'}"

    def short(self) -> str:
        """The days alone, for tables: "daily", "weekdays", "every 4th Mon"."""
        if self.dom is not None and self.dow is not None:
            return ""
        if self.dom is not None:
            which = ", ".join(_ordinal(d) for d in self.dom)
            return (
                f"monthly ({which})"
                if self.month is None
                else f"{which} of {self._months()}"
            )
        if self.dow is None:
            days = "daily"
        elif self.nth:
            days = f"every {self._nth_days()}"
        elif self.dow == [1, 2, 3, 4, 5]:
            days = "weekdays"
        elif self.dow == [0, 6]:
            days = "weekends"
        else:
            days = f"every {', '.join(DAYS[d] for d in self.dow)}"
        return days if self.month is None else f"{days} in {self._months()}"

    def picker(self) -> dict | None:
        """The simple editor's form: one time a day, on weekdays or month days."""
        simple = (
            self.minute is not None
            and self.hour is not None
            and len(self.minute) == len(self.hour) == 1
            and self.month is None
            and not self.nth
            and (self.dom is None or self.dow is None)
            and all(isinstance(d, int) for d in self.dom or ())
        )
        if not simple:
            return None
        return {
            "time": f"{self.hour[0]:02}:{self.minute[0]:02}",
            "dom": self.dom,
            "dow": self.dow,
        }
