"""Tests for pyscript stub generation and stub imports."""

from __future__ import annotations

import ast
from datetime import datetime as dt
from pathlib import Path
from typing import Any

import pytest

from custom_components.pyscript.const import DOMAIN, FOLDER, SERVICE_GENERATE_STUBS
from custom_components.pyscript.stubs import pyscript_builtins
from homeassistant.core import HomeAssistant
from tests.test_init import setup_script


@pytest.mark.asyncio
async def test_generate_stubs_service_writes_files(hass, caplog, monkeypatch):
    """Ensure the generate_stubs service writes expected files into modules/stubs."""

    # Set up pyscript so the service is registered.
    await setup_script(
        hass,
        notify_q=None,
        now=dt(2024, 1, 1, 0, 0, 0),
        source="""
@service
def ready():
    pass
""",
        script_name="/stub_service.py",
    )

    hass.states.async_set(
        "light.lamp",
        "on",
        {
            "valid_attr": 42,
            "invalid attr": "ignored",
        },
    )

    hass.states.async_set("remote.tv", "off", {})

    async def fake_service_descriptions(_hass: HomeAssistant) -> dict[str, dict[str, dict[str, Any]]]:
        return {
            "light": {
                "blink": {
                    "description": "Blink the light once.",
                    "target": {"entity": {"domain": "light"}},
                    "fields": {
                        "brightness": {
                            "required": True,
                            "selector": {"number": {}},
                            "description": "Brightness.",
                        },
                        "speed": {
                            "required": False,
                            "selector": {"select": {"options": ["slow", "fast"]}},
                            "description": "Blink speed.",
                        },
                        "invalid-field": {"required": True, "selector": {"boolean": None}},
                    },
                    "response": {"optional": True},
                }
            },
            "remote": {
                "send_command": {
                    "description": "Send a command.",
                    "fields": {
                        "delay_secs": {
                            "required": False,
                            "default": 0.4,
                            "selector": {"number": {"step": 0.1, "min": 0.0, "max": 5.0}},
                            "description": "Delay between commands.",
                        },
                    },
                },
                "turn_on": {
                    "description": "Turn on remote.",
                    "target": {"entity": {"domain": "remote"}},
                    "fields": {
                        "activity": {
                            "required": False,
                            "selector": {"text": None},
                            "description": "Activity to start.",
                        },
                    },
                },
            },
            "voice_satellite": {
                "show": {
                    "description": "Show something.",
                    "fields": {
                        "pipeline": {
                            "required": False,
                            "default": 1,
                            "selector": {"text": None},
                            "description": "Pipeline name or slot.",
                        },
                    },
                },
            },
        }

    monkeypatch.setattr(
        "custom_components.pyscript.stubs.generator.async_get_all_descriptions", fake_service_descriptions
    )

    stubs_dir = Path(hass.config.path(FOLDER)) / "modules" / "stubs"
    builtins_target = stubs_dir / "pyscript_builtins.py"
    generated_target = stubs_dir / "pyscript_generated.py"

    if stubs_dir.exists():
        # Clean up artifacts from previous runs to avoid false positives.
        for child in stubs_dir.iterdir():
            child.unlink()
    else:
        stubs_dir.mkdir(parents=True, exist_ok=True)

    response: dict[str, Any] = await hass.services.async_call(
        DOMAIN,
        SERVICE_GENERATE_STUBS,
        {},
        blocking=True,
        return_response=True,
    )

    expected_ignored: list[str] = [
        "blink(invalid-field)",
        "light.lamp.invalid attr",
    ]
    assert response["ignored_identifiers"] == sorted(expected_ignored)
    assert response["status"] == "OK"
    assert builtins_target.exists()
    assert generated_target.exists()

    generated_content = generated_target.read_text(encoding="utf-8")
    assert "class light" in generated_content
    assert "class _light_state(StateVal)" in generated_content
    assert "lamp: _light_state" in generated_content
    assert "def blink(self, *, brightness: int, speed" in generated_content
    assert "def blink(*, entity_id: str | list[str], brightness: int, speed:" in generated_content
    assert "Blink the light once." in generated_content
    assert "Literal" in generated_content
    assert "'slow'" in generated_content
    assert "'fast'" in generated_content
    assert "-> dict[str, Any]" in generated_content

    # Fractional number selector produces float annotation.
    assert "delay_secs: float" in generated_content
    # Type mismatch between selector (str) and default (int) widens annotation.
    assert "str | int" in generated_content
    # Entity service with single optional arg preserves the default.
    assert "turn_on(self, activity: str | None=None, *, blocking: bool=..." in generated_content
    # Call kwargs are accepted by both the entity method and the static service method.
    assert "return_response: bool=..." in generated_content

    original_builtins = (
        Path(__file__).resolve().parent.parent
        / "custom_components"
        / "pyscript"
        / "stubs"
        / "pyscript_builtins.py"
    )
    assert builtins_target.read_text(encoding="utf-8") == original_builtins.read_text(encoding="utf-8")

    # Clean up generated files so other tests start with a blank slate.
    generated_target.unlink()
    builtins_target.unlink()
    try:
        stubs_dir.rmdir()
    except OSError:
        # Directory contains other content; leave it in place.
        pass


@pytest.mark.asyncio
async def test_stubs_flatten_additional_fields(pyscript, monkeypatch):
    """Fields nested under "additional_fields" (e.g. light.turn_on) must be flattened, not dropped."""

    hass = pyscript.hass

    async def fake_service_descriptions(_hass: HomeAssistant) -> dict[str, dict[str, dict[str, Any]]]:
        return {
            "light": {
                "turn_on": {
                    "description": "Turn on a light.",
                    "target": {"entity": {"domain": "light"}},
                    "fields": {
                        "transition": {
                            "required": False,
                            "selector": {"number": {}},
                            "description": "Transition.",
                        },
                        "additional_fields": {
                            "collapsed": True,
                            "fields": {
                                "brightness": {
                                    "required": False,
                                    "selector": {"number": {"min": 0, "max": 255}},
                                    "description": "Brightness.",
                                },
                                "xy_color": {
                                    "required": False,
                                    "selector": {"object": None},
                                    "description": "XY color.",
                                },
                            },
                        },
                    },
                }
            }
        }

    monkeypatch.setattr(
        "custom_components.pyscript.stubs.generator.async_get_all_descriptions", fake_service_descriptions
    )

    await pyscript.start()

    stubs_dir = Path(hass.config.path(FOLDER)) / "modules" / "stubs"
    generated_target = stubs_dir / "pyscript_generated.py"
    stubs_dir.mkdir(parents=True, exist_ok=True)

    await hass.services.async_call(DOMAIN, SERVICE_GENERATE_STUBS, {}, blocking=True, return_response=True)

    generated_content = generated_target.read_text(encoding="utf-8")

    # Sibling top-level field survives alongside the flattened ones.
    assert "transition" in generated_content
    # Fields nested under "additional_fields" must be flattened into the signature...
    assert "brightness" in generated_content
    assert "xy_color" in generated_content
    # ...and "additional_fields" itself must not show up as a bogus parameter.
    assert "additional_fields" not in generated_content

    # Cleanup
    for child in stubs_dir.iterdir():
        child.unlink()
    stubs_dir.rmdir()


@pytest.mark.asyncio
async def test_stub_imports_are_ignored(hass, caplog):
    """Verify importing from stubs.* does not raise even when the module is missing."""

    await setup_script(
        hass,
        notify_q=None,
        now=dt(2024, 2, 2, 0, 0, 0),
        source="""
from stubs import helper1
from stubs.fake_module import helper2
from stubs.fake_module.deep import helper3

@service
def stub_import_ready():
    log.info("stub import ready")
""",
        script_name="/stub_import.py",
    )

    assert hass.services.has_service(DOMAIN, "stub_import_ready")
    assert "ModuleNotFoundError" not in caplog.text


@pytest.mark.asyncio
async def test_stubs_include_state_only_entities(hass, caplog, monkeypatch):
    """Entities only in the state machine (not in entity registry) must appear in stubs."""

    await setup_script(
        hass,
        notify_q=None,
        now=dt(2024, 3, 3, 0, 0, 0),
        source="""
@service
def ready2():
    pass
""",
        script_name="/stub_state_only.py",
    )

    # Entity in state machine but NOT in the registry (template entity / zone.home pattern).
    hass.states.async_set(
        "binary_sensor.my_sensor",
        "off",
        {"device_class": "running", "friendly_name": "Van Car Running"},
    )
    hass.states.async_set(
        "zone.home",
        "0",
        {"latitude": 40.0, "longitude": -74.0, "radius": 100, "persons": ["person.me"]},
    )

    # Empty registry - forces all entities to come from state machine only.

    async def fake_service_descriptions(_hass: HomeAssistant) -> dict[str, dict[str, dict[str, Any]]]:
        return {}

    monkeypatch.setattr(
        "custom_components.pyscript.stubs.generator.async_get_all_descriptions", fake_service_descriptions
    )

    stubs_dir = Path(hass.config.path(FOLDER)) / "modules" / "stubs"
    generated_target = stubs_dir / "pyscript_generated.py"
    stubs_dir.mkdir(parents=True, exist_ok=True)

    await hass.services.async_call(DOMAIN, SERVICE_GENERATE_STUBS, {}, blocking=True, return_response=True)

    content = generated_target.read_text(encoding="utf-8")
    assert "my_sensor: _binary_sensor_state" in content
    assert "home: _zone_state" in content

    # Cleanup
    for child in stubs_dir.iterdir():
        child.unlink()
    stubs_dir.rmdir()


@pytest.mark.asyncio
async def test_stubs_flatten_named_sections_and_multiple(pyscript, monkeypatch):
    """Sections of any name must be flattened, and "multiple" selectors accept a value or a list."""

    hass = pyscript.hass

    async def fake_service_descriptions(_hass: HomeAssistant) -> dict[str, dict[str, dict[str, Any]]]:
        return {
            "mailer": {
                "send": {
                    "description": "Send a message.",
                    "fields": {
                        "recipients": {
                            "required": True,
                            "selector": {"text": {"multiple": True}},
                            "description": "Recipients.",
                        },
                        "sender": {
                            "required": False,
                            "default": "admin",
                            "selector": {"text": {"multiple": True}},
                            "description": "Sender.",
                        },
                        "subject": {
                            "required": False,
                            "selector": {"text": None},
                            "description": "Subject.",
                        },
                        "legacy": {
                            "required": False,
                            "fields": "not a section",
                            "description": "Legacy field with a fields key.",
                        },
                        "delivery_options": {
                            "collapsed": True,
                            "fields": {
                                "channels": {
                                    "required": False,
                                    "selector": {"select": {"options": ["email", "sms"], "multiple": True}},
                                    "description": "Channels.",
                                },
                                "camera": {
                                    "required": False,
                                    "selector": {"entity": {"domain": "camera"}},
                                    "description": "Camera.",
                                },
                                "subject": {
                                    "required": False,
                                    "selector": {"number": None},
                                    "description": "Duplicate of a top-level field.",
                                },
                            },
                        },
                        "advanced": {
                            "collapsed": True,
                            "fields": {
                                "camera": {
                                    "required": False,
                                    "selector": {"boolean": None},
                                    "description": "Duplicate of a field in another section.",
                                },
                            },
                        },
                        "extras": {
                            "collapsed": True,
                            "fields": {},
                        },
                        "styled": {
                            "selector": {"text": None},
                            "fields": {
                                "footer": {
                                    "required": False,
                                    "selector": {"text": None},
                                    "description": "Section that also carries a selector.",
                                },
                            },
                        },
                        "color": {
                            "required": False,
                            "default": 0,
                            "selector": {"color_rgb": None},
                            "description": "Compound simple type with a matching default.",
                        },
                        "mode": {
                            "required": False,
                            "default": "fast",
                            "selector": {"select": {"options": ["fast", "slow"]}},
                            "description": "Default is one of the options.",
                        },
                        "payload": {
                            "required": False,
                            "default": "x",
                            "selector": {"object": None},
                            "description": "Any already accepts the default.",
                        },
                    },
                },
                "send_to": {
                    "description": "Send a message to a target.",
                    "target": {"entity": {"domain": "notify"}},
                    "fields": {
                        "entity_id": {
                            "required": False,
                            "selector": {"number": None},
                            "description": "Duplicate of the implicit target argument.",
                        },
                    },
                },
            }
        }

    monkeypatch.setattr(
        "custom_components.pyscript.stubs.generator.async_get_all_descriptions", fake_service_descriptions
    )

    await pyscript.start()

    stubs_dir = Path(hass.config.path(FOLDER)) / "modules" / "stubs"
    generated_target = stubs_dir / "pyscript_generated.py"
    stubs_dir.mkdir(parents=True, exist_ok=True)

    try:
        await hass.services.async_call(
            DOMAIN, SERVICE_GENERATE_STUBS, {}, blocking=True, return_response=True
        )

        generated_content = generated_target.read_text(encoding="utf-8")
        # Duplicate field names must not produce duplicate arguments. ast.parse() accepts
        # those, only compile() reports them, so compile the generated module.
        compile(generated_content, str(generated_target), "exec")
        module = ast.parse(generated_content)
        send = _service_signature(module, "mailer", "send")
        send_to = _service_signature(module, "mailer", "send_to")

        # The sections themselves must not show up as bogus parameters, including an
        # empty section and a section that also carries a selector...
        for section in ("delivery_options", "advanced", "extras", "styled"):
            assert section not in send
        # ...a field with a non-section "fields" key is kept...
        assert send["legacy"] == (None, "None")
        # ...section fields are flattened, the first definition of a duplicate wins...
        assert send["subject"] == ("str | None", "None")
        assert send["camera"] == ("str | None", "None")
        assert send["footer"] == ("str | None", "None")
        # ...a field named like the implicit target argument is skipped...
        assert send_to == {
            "entity_id": ("str | list[str]", None),
            "blocking": ("bool", "..."),
            "return_response": ("bool", "..."),
        }
        # ..."multiple" selectors accept a single value or a list...
        assert send["recipients"] == ("str | list[str]", None)
        assert send["sender"] == ("str | list[str]", "'admin'")
        assert send["channels"] == (
            "Literal['', 'email', 'sms'] | list[Literal['', 'email', 'sms']] | None",
            "None",
        )
        # ...and a default the annotation already accepts doesn't widen it.
        assert send["color"] == ("tuple[int, int, int]", "0")
        assert send["mode"] == ("Literal['', 'fast', 'slow']", "'fast'")
        assert send["payload"] == ("Any", "'x'")
    finally:
        for child in stubs_dir.iterdir():
            child.unlink()
        stubs_dir.rmdir()


def _service_signature(
    module: ast.Module, class_name: str, func_name: str
) -> dict[str, tuple[str | None, str | None]]:
    """Return {arg: (annotation, default)} for the keyword-only args of a generated service."""
    for node in module.body:
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            for func in node.body:
                if isinstance(func, ast.FunctionDef) and func.name == func_name:
                    return {
                        arg.arg: (
                            ast.unparse(arg.annotation) if arg.annotation else None,
                            ast.unparse(default) if default else None,
                        )
                        for arg, default in zip(func.args.kwonlyargs, func.args.kw_defaults, strict=True)
                    }
    raise AssertionError(f"{class_name}.{func_name} not found in generated stubs")


def test_builtins_service_stub():
    """The service stub is both the @service decorator and the service.call() namespace (#788)."""
    service = pyscript_builtins.service
    assert callable(service)
    assert callable(service.call)
    assert callable(service.has_service)
