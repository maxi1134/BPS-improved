DOMAIN = "bps"

# Global diagnostic sensor: receiver self-localization accuracy (CEP95, m).
# Shared by sensor.py (the entity) and __init__.py (the periodic publisher).
ACCURACY_ENTITY_ID = "sensor.bps_position_accuracy"

# hass.data[DOMAIN][SURVEY_CAPTURE_KEY]: {tracker slug: callback(cycle)}. The
# robot survey's recorder (survey.py) registers one for the tag it measures, and
# the tracking loop (__init__.update_receiver_radii) hands it that tracker's
# solver inputs every cycle. Empty, and so free, whenever no survey runs.
SURVEY_CAPTURE_KEY = "survey_capture"

# hass.data[DOMAIN][IDENTITY_LINKS_KEY]: {tracker slug: {receiver: sensor entity
# id}}: the receivers whose distance the tracking loop reads from the sensor
# Bermuda made for that probe under another name (links.py). Rebuilt off the
# 1 s path; empty while every sensor is named after its receiver.
IDENTITY_LINKS_KEY = "identity_links"
