DOMAIN = "bps"

# Seconds between tracking passes: the "update_interval" entry option. 1 s is
# the historical cadence and stays the default; a slower cadence trades position
# latency for Home Assistant time on installs with many trackers or receivers.
# 10 s at most: the Kalman smoothing caps its time step at 10 s and starts over
# after a 30 s gap (KF_MAX_DT_S, KF_MAX_GAP_S in __init__.py), so a longer
# interval would quietly turn the smoothing off.
OPTION_UPDATE_INTERVAL = "update_interval"
DEFAULT_UPDATE_INTERVAL = 1
MIN_UPDATE_INTERVAL = 1
MAX_UPDATE_INTERVAL = 10


def clamp_update_interval(value):
    """An update_interval value as whole seconds within the allowed range.

    Anything that isn't a finite number gives the default.
    """
    try:
        seconds = int(value)
    except (TypeError, ValueError, OverflowError):
        return DEFAULT_UPDATE_INTERVAL
    return min(max(seconds, MIN_UPDATE_INTERVAL), MAX_UPDATE_INTERVAL)

# Global diagnostic sensor: receiver self-localization accuracy (CEP95, m).
# Shared by sensor.py (the entity) and __init__.py (the periodic publisher).
ACCURACY_ENTITY_ID = "sensor.bps_position_accuracy"