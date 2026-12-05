import os
os.environ["ANPR_PLATE_HMAC_PEPPER"] = open("/tmp/anpr_pepper").read().strip()
os.environ["ANPR_DATABASE_URL"] = "sqlite+aiosqlite:////home/ivan/.openclaw/workspace/kpp/anpr-web/anpr.db"
from anpr.cli import serve
serve(host="127.0.0.1", port=8310)
