#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
rm -f state.json state.json.tmp processed.txt replied.txt notices.txt hotel_bot.log run.out
exec python3 hotel_bot.py
