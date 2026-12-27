DOMAIN = "bps"

# Seconds between tracking passes: the "update_interval" entry option. 1 s is
# the historical cadence and stays the default; a slower cadence trades position
# latency for Home Assistant time on installs with many trackers or receivers.
OPTION_UPDATE_INTERVAL = "update_interval"
DEFAULT_UPDATE_INTERVAL = 1
MIN_UPDATE_INTERVAL = 1
MAX_UPDATE_INTERVAL = 30

# Global diagnostic sensor: receiver self-localization accuracy (CEP95, m).
# Shared by sensor.py (the entity) and __init__.py (the periodic publisher).
ACCURACY_ENTITY_ID = "sensor.bps_position_accuracy"