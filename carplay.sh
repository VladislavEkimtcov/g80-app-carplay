#!/bin/sh
# CarPlay: the Apps launcher's entry for this app (app.json "exec": bin/carplay). The unit's Python 2.6
# runs the g80app/1 adapter; it starts the root engine itself (lib/cp_app.py, spec 80). -B: never a .pyc on
# the card (the card is rw while an app runs; a stray .pyc also made the boot prime's RAM stage look stale).
exec ${CP_PYTHON:-python} -B "${G80_APP_DIR:-.}/lib/cp_app.py"
