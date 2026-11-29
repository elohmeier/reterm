"""Shuffle-bag rotation deck, diptych pairing, rolling 5-page window, and wake schedule."""

from __future__ import annotations

import hashlib
import random
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from .db import PhotoDB, PhotoRecord
from .imaging.framing import frame_geometry, photo_matches_frame

PAGE_WINDOW_NAMES = ("today", "next-1", "next-2", "prev-1", "prev-2")
PAGE_WINDOW_TITLES = {
    "today": "Today",
    "next-1": "Next",
    "next-2": "Up Next",
    "prev-1": "Previous",
    "prev-2": "Earlier",
}

COMMON_POSIX_TZ = {
    "Europe/Berlin": "CET-1CEST,M3.5.0,M10.5.0/3",
    "Europe/Paris": "CET-1CEST,M3.5.0,M10.5.0/3",
    "Europe/Zurich": "CET-1CEST,M3.5.0,M10.5.0/3",
    "Europe/Vienna": "CET-1CEST,M3.5.0,M10.5.0/3",
    "Europe/London": "GMT0BST,M3.5.0/1,M10.5.0",
    "UTC": "UTC0",
    "Etc/UTC": "UTC0",
    "America/New_York": "EST5EDT,M3.2.0,M11.1.0",
    "America/Chicago": "CST6CDT,M3.2.0,M11.1.0",
    "America/Denver": "MST7MDT,M3.2.0,M11.1.0",
    "America/Los_Angeles": "PST8PDT,M3.2.0,M11.1.0",
}


def posix_tz_for(iana_tz: str) -> str:
    if iana_tz in COMMON_POSIX_TZ:
        return COMMON_POSIX_TZ[iana_tz]
    # Fallback: read the POSIX TZ footer from the system tzfile if present.
    tz_path = f"/usr/share/zoneinfo/{iana_tz}"
    try:
        raw = open(tz_path, "rb").read()
        lines = raw.splitlines()
        if lines and lines[-1]:
            return lines[-1].decode("ascii")
    except Exception:
        pass
    return "UTC0"


@dataclass(frozen=True)
class DeckSlot:
    slot_id: str
    photo_guids: tuple[str, ...]
    kind: str  # single | diptych
    title: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "slot_id": self.slot_id,
            "photo_guids": list(self.photo_guids),
            "kind": self.kind,
            "title": self.title,
        }


def _slot_id_for(guids: tuple[str, ...]) -> str:
    raw = "|".join(guids)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


def _caption_for_photo(photo: PhotoRecord) -> str:
    if photo.caption.strip():
        return photo.caption.strip()
    date_src = photo.exif_date or photo.date_created
    if len(date_src) >= 10:
        return date_src[:10]
    return photo.stream_name or "Photo"


def build_slots(
    photos: list[PhotoRecord],
    *,
    model: str = "e1004",
    orientation: str = "portrait",
    framing_mode: str = "auto_diptych",
) -> list[DeckSlot]:
    """Group active photos into single and (when auto_diptych) 2-up diptych slots."""
    geom = frame_geometry(model, orientation)
    active = [p for p in photos if not p.hidden]
    if not active:
        return []

    singles: list[DeckSlot] = []
    pair_pool: list[PhotoRecord] = []

    for photo in active:
        effective_mode = (photo.framing_override or framing_mode).lower()
        matches = photo_matches_frame((photo.width, photo.height), geom.canvas_size)
        if effective_mode == "auto_diptych" and not matches and not photo.pinned:
            pair_pool.append(photo)
        else:
            guids = (photo.guid,)
            singles.append(
                DeckSlot(
                    slot_id=_slot_id_for(guids),
                    photo_guids=guids,
                    kind="single",
                    title=_caption_for_photo(photo),
                )
            )

    # Pair opposite-orientation photos deterministically (oldest/newest grouped cleanly).
    pair_pool.sort(key=lambda p: (p.exif_date or p.date_created or "", p.guid))
    diptychs: list[DeckSlot] = []
    idx = 0
    while idx + 1 < len(pair_pool):
        a, b = pair_pool[idx], pair_pool[idx + 1]
        guids = (a.guid, b.guid)
        title = f"{_caption_for_photo(a)} · {_caption_for_photo(b)}"
        diptychs.append(
            DeckSlot(
                slot_id=_slot_id_for(guids),
                photo_guids=guids,
                kind="diptych",
                title=title[:60],
            )
        )
        idx += 2

    if idx < len(pair_pool):
        leftover = pair_pool[idx]
        guids = (leftover.guid,)
        singles.append(
            DeckSlot(
                slot_id=_slot_id_for(guids),
                photo_guids=guids,
                kind="single",
                title=_caption_for_photo(leftover),
            )
        )

    return singles + diptychs


class RotationDeck:
    """Persistent shuffle-bag deck with new-photo priority and rolling 5-page window."""

    KV_KEY = "deck_state"

    def __init__(self, db: PhotoDB, *, rng: random.Random | None = None) -> None:
        self.db = db
        self._rng = rng or random.Random()

    def _load_state(self) -> dict[str, Any]:
        state = self.db.get_kv(self.KV_KEY)
        if isinstance(state, dict):
            return {
                "order": list(state.get("order") or []),
                "cursor": int(state.get("cursor") or 0),
                "last_slot_key": str(state.get("last_slot_key") or ""),
            }
        return {"order": [], "cursor": 0, "last_slot_key": ""}

    def _save_state(self, state: dict[str, Any]) -> None:
        self.db.set_kv(self.KV_KEY, state)

    def sync_deck(
        self,
        photos: list[PhotoRecord],
        *,
        model: str = "e1004",
        orientation: str = "portrait",
        framing_mode: str = "auto_diptych",
        new_photo_guids: list[str] | None = None,
    ) -> list[DeckSlot]:
        """Reconcile persisted shuffle-bag order with the current active slots.

        - Preserves current slot and already-scheduled order.
        - Removes slots that disappeared (deleted/hidden).
        - Places newly added Shared Album photos right after the current slot so
          they appear on the next morning's rotation!
        - Respects pinned photos by promoting the first pinned photo to current.
        """
        slots = build_slots(
            photos, model=model, orientation=orientation, framing_mode=framing_mode
        )
        by_id = {s.slot_id: s for s in slots}
        state = self._load_state()

        if not slots:
            self._save_state({"order": [], "cursor": 0, "last_slot_key": state["last_slot_key"]})
            return []

        old_order: list[str] = state["order"]
        cursor: int = state["cursor"]
        current_id = (
            old_order[cursor] if 0 <= cursor < len(old_order) else None
        )

        kept = [sid for sid in old_order if sid in by_id]
        kept_set = set(kept)
        missing_ids = [s.slot_id for s in slots if s.slot_id not in kept_set]

        new_guid_set = set(new_photo_guids or [])
        priority_ids = [
            sid
            for sid in missing_ids
            if any(g in new_guid_set for g in by_id[sid].photo_guids)
        ]
        other_new_ids = [sid for sid in missing_ids if sid not in set(priority_ids)]
        self._rng.shuffle(other_new_ids)
        self._rng.shuffle(priority_ids)

        if not kept:
            order = priority_ids + other_new_ids
            cursor = 0
        else:
            if current_id in kept:
                cursor = kept.index(current_id)
            else:
                cursor = min(cursor, len(kept) - 1)
            # Insert priority new uploads immediately after the current slot!
            insert_at = cursor + 1
            order = kept[:insert_at] + priority_ids + kept[insert_at:] + other_new_ids

        # If any active photo is pinned, keep its slot at the cursor.
        pinned_guids = {p.guid for p in photos if p.pinned and not p.hidden}
        if pinned_guids:
            pinned_slot_id = next(
                (
                    s.slot_id
                    for s in slots
                    if any(g in pinned_guids for g in s.photo_guids)
                ),
                None,
            )
            if pinned_slot_id and pinned_slot_id in order:
                cursor = order.index(pinned_slot_id)

        state["order"] = order
        state["cursor"] = cursor
        self._save_state(state)
        return [by_id[sid] for sid in order]

    def current_window(
        self,
        photos: list[PhotoRecord],
        *,
        model: str = "e1004",
        orientation: str = "portrait",
        framing_mode: str = "auto_diptych",
    ) -> list[tuple[str, str, DeckSlot]]:
        """Return up to 5 rolling pages: (page_name, title, slot) with 'today' first."""
        ordered = self.sync_deck(
            photos, model=model, orientation=orientation, framing_mode=framing_mode
        )
        if not ordered:
            return []
        state = self._load_state()
        n = len(ordered)
        cursor = state["cursor"] % n

        offsets = [
            ("today", 0),
            ("next-1", 1),
            ("next-2", 2),
            ("prev-1", -1),
            ("prev-2", -2),
        ]
        result: list[tuple[str, str, DeckSlot]] = []
        used_indices: set[int] = set()
        for name, delta in offsets:
            idx = (cursor + delta) % n
            if idx in used_indices:
                continue
            used_indices.add(idx)
            slot = ordered[idx]
            title = PAGE_WINDOW_TITLES[name]
            result.append((name, title, slot))
        return result

    def advance(
        self,
        photos: list[PhotoRecord],
        step: int = 1,
        *,
        model: str = "e1004",
        orientation: str = "portrait",
        framing_mode: str = "auto_diptych",
    ) -> DeckSlot | None:
        """Move forward (+1) or backward (-1), reshuffling when completing a full bag."""
        ordered = self.sync_deck(
            photos, model=model, orientation=orientation, framing_mode=framing_mode
        )
        if not ordered:
            return None

        state = self._load_state()
        order = list(state["order"])
        n = len(order)
        cursor = state["cursor"] % n
        next_cursor = cursor + step

        if next_cursor >= n:
            # Completed a full pass through the shuffle bag: reshuffle avoiding immediate repeat!
            last_id = order[cursor]
            self._rng.shuffle(order)
            if n > 1 and order[0] == last_id:
                order[0], order[-1] = order[-1], order[0]
            next_cursor = 0
        elif next_cursor < 0:
            next_cursor = n - 1

        state["order"] = order
        state["cursor"] = next_cursor
        self._save_state(state)
        by_id = {s.slot_id: s for s in ordered}
        return by_id[order[next_cursor]]

    def select_photo(
        self,
        guid: str,
        photos: list[PhotoRecord],
        *,
        model: str = "e1004",
        orientation: str = "portrait",
        framing_mode: str = "auto_diptych",
    ) -> DeckSlot | None:
        """Jump the deck cursor directly to the slot containing guid."""
        ordered = self.sync_deck(
            photos, model=model, orientation=orientation, framing_mode=framing_mode
        )
        if not ordered:
            return None
        state = self._load_state()
        for idx, slot in enumerate(ordered):
            if guid in slot.photo_guids:
                state["cursor"] = idx
                self._save_state(state)
                return slot
        return None

    def mark_rotation_slot(self, slot_key: str) -> None:
        state = self._load_state()
        state["last_slot_key"] = slot_key
        self._save_state(state)

    def last_rotation_slot(self) -> str:
        return self._load_state()["last_slot_key"]


def compute_wake_epochs(
    now: datetime,
    schedule_times: list[str],
    tz_name: str,
    *,
    days: int = 7,
    wake_offset_minutes: int = 2,
) -> list[int]:
    """Compute ascending wake epochs for the next `days` days at configured HH:MM times."""
    tz = ZoneInfo(tz_name)
    local_now = now.astimezone(tz)
    parsed_times: list[time] = []
    for item in schedule_times:
        parts = item.strip().split(":")
        if len(parts) == 2:
            parsed_times.append(time(int(parts[0]), int(parts[1])))
    if not parsed_times:
        parsed_times = [time(6, 30)]
    parsed_times.sort()

    min_epoch = int(local_now.timestamp()) + 30
    epochs: list[int] = []
    start_day = local_now.date()
    for d in range(days + 1):
        day = start_day + timedelta(days=d)
        for t in parsed_times:
            dt = datetime.combine(day, t, tzinfo=tz) + timedelta(
                minutes=wake_offset_minutes
            )
            ep = int(dt.timestamp())
            if ep >= min_epoch:
                epochs.append(ep)
    epochs.sort()
    return epochs[:96]


def build_schedule_payload(
    now: datetime,
    schedule_times: list[str],
    tz_name: str,
    home_sha256: str = "",
) -> dict[str, Any]:
    """Build retained reterm/<device_id>/schedule payload (no staleness badge for art frames)."""
    wakes = compute_wake_epochs(now, schedule_times, tz_name, days=7)
    payload: dict[str, Any] = {
        "wake": wakes,
        "tz": posix_tz_for(tz_name),
    }
    if home_sha256:
        payload["sha256"] = home_sha256
    return payload


def current_due_slot_key(
    now: datetime, schedule_times: list[str], tz_name: str
) -> str | None:
    """Return 'YYYY-MM-DD HH:MM' for the most recent scheduled time already reached today."""
    tz = ZoneInfo(tz_name)
    local_now = now.astimezone(tz)
    due: list[datetime] = []
    for item in schedule_times:
        parts = item.strip().split(":")
        if len(parts) == 2:
            dt = datetime.combine(
                local_now.date(), time(int(parts[0]), int(parts[1])), tzinfo=tz
            )
            if dt <= local_now:
                due.append(dt)
    if not due:
        return None
    latest = max(due)
    return latest.strftime("%Y-%m-%d %H:%M")
