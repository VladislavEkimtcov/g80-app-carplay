#!/bin/sh
# CarPlay service: the Apps launcher starts this at boot (app.json "service": bin/carplay-service; spec 30
# section 10). cwd is /, fd 3 = g80svc/1. -B: never a .pyc on the card. Options: CARPLAY_ON_PLUG,
# WARM_AT_BOOT in data/config.txt (a Documents/carplay/config.txt copy wins); both 0 = it exits at once.
exec ${CP_PYTHON:-python} -B "${G80_APP_DIR:-.}/lib/cp_service.py"
