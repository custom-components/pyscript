"""Load Pyscript stores without mistaking damaged files for a first install."""

from pathlib import Path
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

Records = dict[str, dict[str, Any]]


def _has_store_file(filename: str) -> bool:
    """Check for the store or a recovery copy HA kept on an earlier start."""
    path = Path(filename)
    return path.exists() or any(path.parent.glob(f"{path.name}.corrupt.*"))


async def async_load_store(hass: HomeAssistant, store: Store[Records]) -> Records | None:
    """Return None only for a new store."""
    # HA can move malformed JSON aside and return None, just as for a first install.
    existed = await hass.async_add_executor_job(_has_store_file, store.path)
    data = await store.async_load()
    if data is None and existed:
        raise ValueError(f"Could not load existing file. Restore {store.path} from backup.")
    return data
