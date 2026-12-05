"""
Application Mode startup script: builds the crossarb dashboard when the server starts, so
http://localhost:10000/iframe/widget/?name=crossarb_dashboard works right after `make up`.

It exec()s the notebook in this script's globals, which are the console's global scope, so the
widget and every `ca_*` table are ordinary globals: re-running the notebook from the IDE reuses
the same registry (push subscription, episode tracker, log) and rebinds the widget.
A failure (QuestDB not ready yet) is retried, 5 attempts 5 s apart, then logged: the server still starts.
"""

import time
import traceback

_NOTEBOOK = "/data/storage/notebooks/crossarb_dashboard.py"

for _attempt in range(1, 6):
    try:
        with open(_NOTEBOOK) as _f:
            exec(compile(_f.read(), _NOTEBOOK, "exec"), globals())
        break
    except Exception:
        print(
            f"[crossarb startup] attempt {_attempt} failed:\n{traceback.format_exc()}", flush=True
        )
        time.sleep(5)
