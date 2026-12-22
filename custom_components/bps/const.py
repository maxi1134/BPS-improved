DOMAIN = "bps"

# Global diagnostic sensor: receiver self-localization accuracy (CEP95, m).
# Shared by sensor.py (the entity) and __init__.py (the periodic publisher).
ACCURACY_ENTITY_ID = "sensor.bps_position_accuracy"

# hass.data[DOMAIN][SURVEY_CAPTURE_KEY]: {tracker slug: callback(cycle)}. The
# robot survey's recorder (survey.py) registers one for the tag it measures, and
# the tracking loop (__init__.update_receiver_radii) hands it that tracker's
# solver inputs every cycle. Empty, and so free, whenever no survey runs.
SURVEY_CAPTURE_KEY = "survey_capture"