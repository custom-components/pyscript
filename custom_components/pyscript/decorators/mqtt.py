"""Mqtt decorator."""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING

import voluptuous as vol

from homeassistant.core import CALLBACK_TYPE
from homeassistant.helpers.importlib import async_import_module

from ..decorator_abc import DispatchData, WaitUntilDecorator
from .base import AutoKwargsDecorator, ExpressionDecorator

if TYPE_CHECKING:
    from homeassistant.components import mqtt

_LOGGER = logging.getLogger(__name__)


class MQTTTriggerDecorator(WaitUntilDecorator, ExpressionDecorator, AutoKwargsDecorator):
    """Implementation for @mqtt_trigger."""

    name = "mqtt_trigger"
    args_schema = vol.Schema(
        vol.All([vol.Coerce(str)], vol.Length(min=1, max=2, msg="expected 1 or 2 arguments"))
    )
    kwargs_schema = vol.Schema({vol.Optional("encoding", default="utf-8"): str})

    encoding: str

    remove_listener_callback: CALLBACK_TYPE | None = None

    async def validate(self) -> None:
        """Validate the MQTT trigger."""
        await super().validate()
        if len(self.args) == 2:
            self.create_expression(self.args[1])

    async def _mqtt_message_handler(self, mqttmsg: mqtt.ReceiveMessage) -> None:
        func_args = {
            "trigger_type": "mqtt",
            "topic": mqttmsg.topic,
            "payload": mqttmsg.payload,
            "qos": mqttmsg.qos,
            "retain": mqttmsg.retain,
        }
        try:
            func_args["payload_obj"] = json.loads(mqttmsg.payload)
        except ValueError:
            pass
        if self.has_expression():
            if not await self.check_expression_vars(func_args):
                return
        await self.dispatch(DispatchData(func_args))

    async def start(self) -> None:
        """Start the MQTT trigger."""
        await super().start()
        topic = self.args[0]
        mqtt = await async_import_module(self.dm.hass, "homeassistant.components.mqtt")
        self.remove_listener_callback = await mqtt.async_subscribe(
            self.dm.hass,
            topic,
            self._mqtt_message_handler,
            encoding=self.encoding,
            qos=0,
        )

    async def stop(self) -> None:
        """Stop the MQTT trigger."""
        await super().stop()
        if self.remove_listener_callback:
            self.remove_listener_callback()
