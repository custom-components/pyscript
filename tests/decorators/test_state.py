"""Test pyscript state decorators."""

import pytest


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("expr", "active"),
    [
        ("False", False),
        ("0", False),
        ("None", False),
        ("''", False),
        ("[]", False),
        # undefined state variables are None
        ("pyscript.no_such_entity", False),
        ("True", True),
        ("1", True),
        ("'off'", True),
        ("[0]", True),
    ],
)
async def test_state_active_truthiness(hass, pyscript, expr, active):
    """A falsy @state_active result blocks the trigger, a truthy one lets it through (#971)."""
    hass.states.async_set("pyscript.release", "off")
    await pyscript.start(f"""
@event_trigger("test_event")
@state_active("pyscript.release == 'on' or ({expr})")
def func(seq):
    pyscript.done = seq
""")
    hass.bus.async_fire("test_event", {"seq": 1})
    await hass.async_block_till_done()
    # the trigger task handles events in order, so a call for seq 1 would report before seq 2
    hass.states.async_set("pyscript.release", "on")
    hass.bus.async_fire("test_event", {"seq": 2})
    if active:
        await pyscript.wait_done(1)
    await pyscript.wait_done(2)


async def test_state_active_var_created_later(pyscript):
    """@state_active sees a state variable that didn't exist at its first check."""
    await pyscript.start("""
@event_trigger("test_event")
@state_active("pyscript.gate == 'on'")
def func():
    pyscript.done = "done"
""")
    hass = pyscript.hass
    hass.bus.async_fire("test_event")
    await hass.async_block_till_done()
    hass.states.async_set("pyscript.gate", "on")
    hass.bus.async_fire("test_event")
    await pyscript.wait_done("done")
