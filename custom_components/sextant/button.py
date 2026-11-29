"""A "Release" button on each tracked thing's device: lets the thing go from a
room or floor it is wrongly held in (release_thing), the same as the Live
page's Release and the sextant.release action."""
from importlib import import_module

from homeassistant.components.button import ButtonEntity
from homeassistant.core import callback
from homeassistant.exceptions import Unauthorized
from homeassistant.helpers.entity import DeviceInfo

RELEASE_PREFIX = "sextant_release_"


class SextantReleaseButton(ButtonEntity):
    _attr_should_poll = False
    _attr_icon = "mdi:lock-open-variant-outline"

    def __init__(self, thing):
        self.thing = thing
        self._attr_name = f"{thing} Sextant Release"
        self._attr_unique_id = f"{RELEASE_PREFIX}{thing}"
        self.entity_id = f"button.{thing}_sextant_release"
        # The thing's own Sextant device, as sensor.CustomDistanceSensor describes it.
        self._attr_device_info = DeviceInfo(identifiers={("sextant", thing)}, name=thing, manufacturer="Sextant",
                                            model="Tracked thing", configuration_url="homeassistant://sextant")

    async def async_press(self):
        # Changes are for administrators (the action and the Live page's Release check too); an
        # automation, with no user, may.
        user_id = getattr(self._context, "user_id", None) if getattr(self, "_context", None) else None
        if user_id is not None:
            user = await self.hass.auth.async_get_user(user_id)
            if user is None or not user.is_admin:
                raise Unauthorized(context=self._context)
        import_module(__package__).release_thing(self.hass, self.thing)


@callback
def ensure_release_buttons(hass, things):
    """A button for each thing in ``things`` that has none yet; O(things) lookups in steady state."""
    cache, add = hass.data.get("sextant_buttons"), hass.data.get("sextant_button_add")
    if cache is None or add is None:
        return
    new = [cache.setdefault(t, SextantReleaseButton(t)) for t in things if t and t not in cache]
    if new:
        add(new, update_before_add=False)


async def async_setup_entry(hass, config_entry, async_add_entities):
    hass.data.setdefault("sextant_buttons", {})
    hass.data["sextant_button_add"] = async_add_entities
    from .sensor import things_with_sensors  # noqa: PLC0415
    ensure_release_buttons(hass, things_with_sensors(hass))
    return True
