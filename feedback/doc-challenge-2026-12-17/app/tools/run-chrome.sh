#!/bin/sh
# Headless Chrome on the assigned debug port 9239.
exec "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" --headless=new --remote-debugging-port=9239 \
  --user-data-dir="${1:-/tmp/lynpy-chrome}" --no-first-run --no-default-browser-check about:blank
