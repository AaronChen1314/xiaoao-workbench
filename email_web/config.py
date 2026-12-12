"""Legacy configuration compatibility.

Production accounts and mailbox credentials are stored in PostgreSQL.  A new,
empty database may bootstrap only the system administrator from the
BOOTSTRAP_SYSTEM_ADMIN_PASSWORD environment variable.
"""

USERS_CONFIG = []
EMAILS_CONFIG = []
