"""
Read-only helper script for the Burgess Buddy Daily Log Review automation.
Fetches:
  1. Last 24h rows from [ai].[AgentChatLogs] where GeneratedSql IS NOT NULL
     (joined to [dbo].[tblUser] when permitted), ordered by UserId ASC, CreatedAt ASC.
  2. Current 'CompanyRules' from [ai].[AgentGlobalSettings] and personal rules from [ai].[UserAgentSettings].
  3. Current column list of all views in the [ai] schema from INFORMATION_SCHEMA.COLUMNS.
"""
import json
import os
import re
from pathlib import Path

WORKSPACE_DIR = Path("/Users/jerrywilliams/Projects/burgess-buddy")
CNF_PATH = WORKSPACE_DIR / "openssl_legacy.cnf"
if CNF_PATH.exists():
    os.environ["OPENSSL_CONF"] = str(CNF_PATH)

from dotenv import load_dotenv
from sqlalchemy import URL, create_engine, text


def get_engine():
    # 1. Check appsettings.json in current directory, workspace, or BurgessPortalBackend if present
    for candidate in [
        Path.cwd() / "appsettings.json",
        WORKSPACE_DIR / "appsettings.json",
        Path("/Users/jerrywilliams/projects/BurgessPortalBackend/BurgessApi/appsettings.json"),
    ]:
        if candidate.exists():
            try:
                cfg = json.loads(candidate.read_text())
                conn_strs = cfg.get("ConnectionStrings", {})
                raw = next(iter(conn_strs.values()), "") if conn_strs else ""
                server_m = re.search(r"(?:Server|Data Source)=([^;]+)", raw, re.I)
                db_m = re.search(r"(?:Database|Initial Catalog)=([^;]+)", raw, re.I)
                uid_m = re.search(r"(?:User ID|UID)=([^;]+)", raw, re.I)
                pwd_m = re.search(r"(?:Password|PWD)=([^;]+)", raw, re.I)
                if server_m and db_m and uid_m and pwd_m:
                    url = URL.create(
                        "mssql+pymssql",
                        username=uid_m.group(1),
                        password=pwd_m.group(1),
                        host=server_m.group(1),
                        database=db_m.group(1),
                    )
                    eng = create_engine(url, connect_args={"timeout": 10, "login_timeout": 10})
                    with eng.connect() as c:
                        c.execute(text("SELECT 1"))
                    return eng
            except Exception:
                pass

    # 2. Fall back to .env in /Users/jerrywilliams/Projects/burgess-buddy
    load_dotenv(WORKSPACE_DIR / ".env", override=True)
    for host in [os.getenv("DB_SERVER"), "10.13.2.96"]:
        if not host:
            continue
        try:
            url = URL.create(
                "mssql+pymssql",
                username=os.getenv("DB_USER"),
                password=os.getenv("DB_PASSWORD"),
                host=host,
                database=os.getenv("DB_NAME"),
            )
            eng = create_engine(url, connect_args={"timeout": 10, "login_timeout": 10})
            with eng.connect() as c:
                c.execute(text("SELECT 1"))
            return eng
        except Exception:
            continue
    raise RuntimeError("Unable to connect to BORE SQL Server in read-only mode.")


def main():
    engine = get_engine()
    with engine.connect() as conn:
        # Ensure pymssql/FreeTDS does not truncate NVARCHAR(MAX) at 4096 bytes (2048 chars)
        conn.execute(text("SET TEXTSIZE 2147483647;"))

        # 1. Fetch chat logs from last 24 hours (CreatedAt is stored in UTC via SYSUTCDATETIME())
        tbl_user_accessible = True
        try:
            logs = conn.execute(text("""
                SELECT l.*, u.UserName
                FROM [ai].[AgentChatLogs] l
                LEFT JOIN [dbo].[tblUser] u ON l.UserId = u.UserID
                WHERE l.CreatedAt >= DATEADD(hour, -24, SYSUTCDATETIME())
                  AND l.GeneratedSql IS NOT NULL
                ORDER BY l.UserId ASC, l.CreatedAt ASC
            """)).mappings().all()
        except Exception:
            tbl_user_accessible = False
            logs = conn.execute(text("""
                SELECT l.*, CAST(NULL AS nvarchar(255)) AS UserName
                FROM [ai].[AgentChatLogs] l
                WHERE l.CreatedAt >= DATEADD(hour, -24, SYSUTCDATETIME())
                  AND l.GeneratedSql IS NOT NULL
                ORDER BY l.UserId ASC, l.CreatedAt ASC
            """)).mappings().all()

        # 2. Fetch CompanyRules from [ai].[AgentGlobalSettings] & personal rules from [ai].[UserAgentSettings]
        global_settings = conn.execute(text("""
            SELECT SettingKey, SettingValue, UpdatedByUserId, UpdatedAt
            FROM [ai].[AgentGlobalSettings]
        """)).mappings().all()

        user_settings = conn.execute(text("""
            SELECT UserId, CustomInstructions, UpdatedAt
            FROM [ai].[UserAgentSettings]
            ORDER BY UserId ASC
        """)).mappings().all()

        # 3. Fetch column list of all views in [ai] schema
        view_cols = conn.execute(text("""
            SELECT c.TABLE_NAME, c.COLUMN_NAME, c.DATA_TYPE
            FROM INFORMATION_SCHEMA.COLUMNS c
            JOIN INFORMATION_SCHEMA.VIEWS v
              ON c.TABLE_SCHEMA = v.TABLE_SCHEMA AND c.TABLE_NAME = v.TABLE_NAME
            WHERE c.TABLE_SCHEMA = 'ai'
            ORDER BY c.TABLE_NAME, c.ORDINAL_POSITION
        """)).mappings().all()

    views = {}
    for r in view_cols:
        views.setdefault(f"[ai].[{r['TABLE_NAME']}]", []).append(
            f"{r['COLUMN_NAME']} ({r['DATA_TYPE']})"
        )

    payload = {
        "tbl_user_accessible": tbl_user_accessible,
        "chat_log_count_last_24h": len(logs),
        "chat_logs": [dict(r) for r in logs],
        "global_settings": [dict(r) for r in global_settings],
        "user_settings": [dict(r) for r in user_settings],
        "ai_views_columns": views,
    }
    print(json.dumps(payload, default=str, indent=2))


if __name__ == "__main__":
    main()
