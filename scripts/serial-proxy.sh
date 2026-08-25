#!/bin/bash
# Exposes the Uno's USB serial port on TCP :9600 for the containerized bridge
# (Docker on macOS cannot access USB devices directly). Restarts on disconnect.
PORT="${1:-/dev/cu.usbmodem101}"
while true; do
  if [ -e "$PORT" ]; then
    socat TCP-LISTEN:9600,reuseaddr "$PORT",ispeed=115200,ospeed=115200,raw,echo=0
    echo "serial-proxy: socat exited, retrying in 2s"
  else
    echo "serial-proxy: $PORT not present, waiting"
  fi
  sleep 2
done
