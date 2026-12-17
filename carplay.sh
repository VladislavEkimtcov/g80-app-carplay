#!/bin/sh
# CarPlay: the Apps launcher's entry for this app (app.json "exec": bin/carplay). The unit's Python 2.6
# runs the g80app/1 adapter; it starts the root engine itself (lib/cp_app.py, spec 80).
exec ${CP_PYTHON:-python} "${G80_APP_DIR:-.}/lib/cp_app.py"
