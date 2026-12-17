"""Save and restore state.persist() variables for one Home Assistant instance."""

from copy import deepcopy
import json
import logging
import os
from typing import Any

from homeassistant.const import EVENT_HOMEASSISTANT_STOP, EVENT_STATE_CHANGED
from homeassistant.core import Event, HomeAssistant, State, callback, valid_entity_id
from homeassistant.helpers.event import EventStateChangedData
from homeassistant.helpers.json import JSONEncoder, json_bytes
from homeassistant.helpers.storage import Store

from .const import DOMAIN, LOGGER_PATH

_LOGGER = logging.getLogger(LOGGER_PATH + ".persistence")
SAVE_DELAY = 60
Records = dict[str, dict[str, Any]]


def _record(state: State) -> dict[str, Any]:
    """Validate and detach attributes so later mutations cannot spoil a good snapshot."""
    return {
        "state": state.state,
        "attributes": json.loads(json_bytes(state.attributes)),
    }


def _legacy_states(hass: HomeAssistant) -> Records:
    """Read the pre-Store cache once, before HA drops old states from its next dump."""
    # Keep setup working even if HA removes this internal constant.
    # pylint: disable-next=import-outside-toplevel
    from homeassistant.helpers.restore_state import DATA_RESTORE_STATE

    restore_data = hass.data[DATA_RESTORE_STATE]
    states = getattr(restore_data, "last_states_by_entity_id", None)
    if states is None:
        states = restore_data.last_states  # type: ignore[attr-defined]  # HA < 2026.11

    records: Records = {}
    for name, entry in states.items():
        if name.startswith(f"{DOMAIN}."):
            try:
                records[name] = _record(entry.state)
            except Exception as exc:
                _LOGGER.warning("Cannot import %s: %s", name, exc)
    return records


class StatePersistence:
    """Keep saved snapshots separate from names registered in this HA run."""

    def __init__(self, hass: HomeAssistant) -> None:
        """Create a single store shared across script and config entry reloads."""
        self._hass = hass
        self._store = Store[Records](hass, 1, f"{DOMAIN}.states", atomic_writes=True, encoder=JSONEncoder)
        self._saved: Records = {}
        self._active: set[str] = set()
        self._failed: set[str] = set()
        self._started = False
        self._writable = False
        self._pending = False
        self._final_save_armed = False

    async def async_load(self) -> None:
        """Restore variables before any script runs, including scripts that read before persist()."""
        try:
            # HA moves malformed files aside and returns None, just as for a first install.
            existed = await self._hass.async_add_executor_job(os.path.exists, self._store.path)
            records = await self._store.async_load()
            if records is None and existed:
                raise ValueError("existing state file could not be loaded")
            if records is not None and not isinstance(records, dict):
                raise ValueError("expected a mapping of entity IDs")
        except Exception as exc:
            _LOGGER.error("Cannot load pyscript states, saving disabled for this run: %s", exc)
            return

        self._writable = True
        if records is None:
            await self._async_import()
        else:
            self._restore(records)

        self._hass.bus.async_listen(EVENT_STATE_CHANGED, self._changed, event_filter=self._tracked)

    async def _async_import(self) -> None:
        """Mark even an empty import as complete so deleted states stay deleted."""
        try:
            records = _legacy_states(self._hass)
        except Exception as exc:
            _LOGGER.warning("Cannot import legacy pyscript states: %s", exc)
            return
        self._restore(records)
        try:
            await self._store.async_save(self._saved)
            # Some HA versions log write failures instead of raising them.
            if self._saved and await self._store.async_load() != self._saved:
                _LOGGER.error("Could not verify imported pyscript states")
                self._schedule_save()
        except Exception as exc:
            _LOGGER.error("Cannot save imported pyscript states: %s", exc)
            self._schedule_save()

    def _restore(self, records: Records) -> None:
        """Reject invalid records individually and only restore our own domain."""
        for name, record in records.items():
            try:
                if not name.startswith(f"{DOMAIN}.") or not valid_entity_id(name):
                    raise ValueError("invalid pyscript entity ID")
                if not isinstance(record, dict):
                    raise ValueError("expected a record mapping")
                if not isinstance(record["state"], str) or not isinstance(record["attributes"], dict):
                    raise ValueError("invalid state or attributes")
                attributes = record["attributes"]
                self._hass.states.async_set(name, record["state"], deepcopy(attributes))
            except Exception as exc:
                _LOGGER.warning("Cannot restore %s: %s", name, exc)
                continue
            self._saved[name] = {"state": record["state"], "attributes": attributes}

    def persist(self, name: str) -> None:
        """Register even a name that has no current state or default."""
        self._active.add(name.lower())
        self._schedule_save()

    @callback
    def started(self, hass: HomeAssistant) -> None:
        """Schedule pruning of saved names that were not registered in this run."""
        if self._started:
            return
        self._started = True
        if self._saved.keys() - self._active:
            self._schedule_save()

    @callback
    def _tracked(self, data: EventStateChangedData) -> bool:
        """Keep unregistered snapshots unchanged unless explicitly deleted."""
        name = data["entity_id"]
        return name in self._active or (name in self._saved and data.get("new_state") is None)

    @callback
    def _changed(self, event: Event[EventStateChangedData]) -> None:
        """Include writes and deletions made outside pyscript."""
        if event.data.get("new_state") is None:
            name = event.data["entity_id"]
            self._saved.pop(name, None)
            self._failed.discard(name)
        self._schedule_save()

    def _schedule_save(self) -> None:
        """Keep the first deadline, even when a variable changes continuously."""
        if self._writable and not self._pending:
            if not self._final_save_armed:
                self._hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, self._save_at_stop)
                self._final_save_armed = True
            self._pending = True
            self._store.async_delay_save(self._snapshot, SAVE_DELAY)

    @callback
    def _save_at_stop(self, _event: Event) -> None:
        """Request a final snapshot even if the last delayed write appeared to finish."""
        # Store can log a disk failure without telling us. Keep pending batches
        # intact, otherwise request one more write during HA's final write phase.
        self._schedule_save()

    def _snapshot(self) -> Records:
        """Read the latest HA states at write time and retain the last good value on error."""
        self._pending = False
        if self._started:
            if dropped := sorted(self._saved.keys() - self._active):
                for name in dropped:
                    del self._saved[name]
                _LOGGER.warning(
                    "Dropping saved pyscript state not passed to state.persist() in this run: %s",
                    ", ".join(dropped),
                )

        for name in self._active:
            state = self._hass.states.get(name)
            if state is None:
                self._saved.pop(name, None)
                continue
            try:
                self._saved[name] = _record(state)
                self._failed.discard(name)
            except Exception as exc:
                if name not in self._failed:
                    _LOGGER.warning("Cannot save %s, keeping previous value if available: %s", name, exc)
                    self._failed.add(name)
        return self._saved.copy()

    async def async_flush(self) -> None:
        """Flush a pending batch on entry unload. Store handles HA shutdown."""
        if self._pending:
            await self._store.async_save(self._snapshot())
