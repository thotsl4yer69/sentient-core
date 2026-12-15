#!/bin/sh
# sc-sdr: rtl_433 on the Orin's RTL-SDR dongle, decoded radio (433/915 MHz sensors) to MQTT.
# Started by udev when an RTL2832U dongle is plugged in (99-sc-sdr.rules); it ends when the
# dongle is pulled. Topics: rtl_433/orin/events, rtl_433/orin/devices/..., bridged to Home
# Assistant (ha-bridge.conf: rtl_433/orin/# out), where the rtl_433 MQTT Auto Discovery app
# and sc-core's senses pick them up.
# Settings in /etc/sc/sdr.env (optional): SC_SDR_FREQ (default 433.92M), SC_SDR_HOP (e.g.
# "-f 433.92M -f 915M -H 60" to hop), SC_SDR_GAIN (default automatic).
set -eu
. /etc/sc/mqtt.env
[ -f /etc/sc/sdr.env ] && . /etc/sc/sdr.env
FREQ_ARGS=${SC_SDR_HOP:-"-f ${SC_SDR_FREQ:-433.92M}"}
GAIN_ARGS=${SC_SDR_GAIN:+-g $SC_SDR_GAIN}
BASE=rtl_433/orin
# shellcheck disable=SC2086
exec /usr/bin/rtl_433 $FREQ_ARGS $GAIN_ARGS -M time:iso -M level -M protocol -C si \
  -F "mqtt://127.0.0.1:1883,user=${SC_MQTT_USER},pass=${SC_MQTT_PASSWORD},retain=0,events=${BASE}/events,states=${BASE}/states,devices=${BASE}/devices[/model][/id][/channel]"
