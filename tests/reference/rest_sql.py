"""One QuestDB REST /exec helper (stdlib only) shared by init_questdb_tables and QuestDBWriter."""

import json
import os
import urllib.parse
import urllib.request

# Seconds before a request gives up (a hung QuestDB must not block init or a writer forever).
TIMEOUT_S = float(os.environ.get("QUESTDB_REST_TIMEOUT_S", "30"))


def rest_sql(url, sql, token=None, timeout=None):
    """Run `sql` against a /exec URL. Returns the parsed JSON, {"ddl": "OK"} for an empty body,
    None on any error (printed)."""
    full_url = f"{url}?{urllib.parse.urlencode({'query': sql})}"
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    try:
        with urllib.request.urlopen(
            urllib.request.Request(full_url, headers=headers),
            timeout=TIMEOUT_S if timeout is None else timeout,
        ) as response:
            text = response.read().decode()
        return {"ddl": "OK"} if text.strip() == "" else json.loads(text)
    except Exception as e:
        print(f"Error executing SQL: {e}")
        return None
