"""SQLite-backed accounts, password verification, and opaque browser sessions."""

import hashlib
import hmac
import secrets
import sqlite3
import time
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

AUTH_COOKIE_NAME = "burraq_session"
PASSWORD_ITERATIONS = 600_000
PASSWORD_HASH_NAME = "sha256"
PASSWORD_SALT_BYTES = 16
SESSION_TOKEN_BYTES = 32
_DUMMY_SALT = bytes(PASSWORD_SALT_BYTES)
_DUMMY_HASH = hashlib.pbkdf2_hmac(
    PASSWORD_HASH_NAME,
    b"not a real account password",
    _DUMMY_SALT,
    PASSWORD_ITERATIONS,
)


@dataclass(frozen=True)
class AuthenticatedUser:
    """Public user identity resolved from an authenticated session."""

    id: int
    name: str
    email: str


class AuthService:
    """Stores password hashes and revocable, expiring browser sessions in SQLite."""

    def __init__(self, database_path: str | Path, session_ttl_seconds: int) -> None:
        self.database_path = Path(database_path)
        self.session_ttl_seconds = session_ttl_seconds
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize_database()

    @contextmanager
    def _connection(self) -> Generator[sqlite3.Connection, None, None]:
        connection = sqlite3.connect(self.database_path, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        try:
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def _initialize_database(self) -> None:
        with self._connection() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS users (
                    id INTEGER PRIMARY KEY,
                    name TEXT NOT NULL,
                    email TEXT NOT NULL UNIQUE COLLATE NOCASE,
                    password_salt BLOB NOT NULL,
                    password_hash BLOB NOT NULL,
                    google_subject TEXT,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS auth_sessions (
                    token_hash TEXT PRIMARY KEY,
                    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    expires_at INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_auth_sessions_expiry
                    ON auth_sessions(expires_at);
                CREATE TABLE IF NOT EXISTS interview_sessions (
                    session_id TEXT PRIMARY KEY,
                    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE
                );
                """
            )
            user_columns = {
                row["name"] for row in connection.execute("PRAGMA table_info(users)")
            }
            if "google_subject" not in user_columns:
                connection.execute("ALTER TABLE users ADD COLUMN google_subject TEXT")
            connection.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS idx_users_google_subject
                    ON users(google_subject) WHERE google_subject IS NOT NULL
                """
            )

    @staticmethod
    def _password_hash(password: str, salt: bytes) -> bytes:
        return hashlib.pbkdf2_hmac(
            PASSWORD_HASH_NAME,
            password.encode("utf-8"),
            salt,
            PASSWORD_ITERATIONS,
        )

    @staticmethod
    def _token_hash(token: str) -> str:
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    def _create_session(
        self, connection: sqlite3.Connection, user_id: int
    ) -> str:
        token = secrets.token_urlsafe(SESSION_TOKEN_BYTES)
        connection.execute(
            "INSERT INTO auth_sessions (token_hash, user_id, expires_at) VALUES (?, ?, ?)",
            (
                self._token_hash(token),
                user_id,
                int(time.time()) + self.session_ttl_seconds,
            ),
        )
        return token

    def register(
        self, name: str, email: str, password: str
    ) -> tuple[AuthenticatedUser, str] | None:
        """Create an account and authenticated session, or return None for a duplicate email."""
        salt = secrets.token_bytes(PASSWORD_SALT_BYTES)
        password_hash = self._password_hash(password, salt)
        created_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

        with self._connection() as connection:
            try:
                cursor = connection.execute(
                    """
                    INSERT INTO users (name, email, password_salt, password_hash, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (name, email, salt, password_hash, created_at),
                )
            except sqlite3.IntegrityError:
                return None

            user_id = int(cursor.lastrowid)
            token = self._create_session(connection, user_id)
        return AuthenticatedUser(user_id, name, email), token

    def login(
        self, email: str, password: str
    ) -> tuple[AuthenticatedUser, str] | None:
        """Verify credentials and issue a new opaque session cookie token."""
        with self._connection() as connection:
            row = connection.execute(
                "SELECT id, name, email, password_salt, password_hash FROM users WHERE email = ?",
                (email,),
            ).fetchone()

        if row is None:
            hmac.compare_digest(self._password_hash(password, _DUMMY_SALT), _DUMMY_HASH)
            return None

        password_hash = self._password_hash(password, bytes(row["password_salt"]))
        if not hmac.compare_digest(password_hash, bytes(row["password_hash"])):
            return None

        user = AuthenticatedUser(int(row["id"]), row["name"], row["email"])
        with self._connection() as connection:
            connection.execute(
                "DELETE FROM auth_sessions WHERE expires_at <= ?", (int(time.time()),)
            )
            token = self._create_session(connection, user.id)
        return user, token

    def login_with_google(
        self, name: str, email: str, google_subject: str
    ) -> tuple[AuthenticatedUser, str] | None:
        """Create or safely link a verified Google identity and issue a session."""
        with self._connection() as connection:
            row = connection.execute(
                "SELECT id, name, email, google_subject FROM users WHERE google_subject = ?",
                (google_subject,),
            ).fetchone()

            if row is None:
                row = connection.execute(
                    "SELECT id, name, email, google_subject FROM users WHERE email = ?",
                    (email,),
                ).fetchone()
                if row is not None and row["google_subject"] not in (None, google_subject):
                    return None

            if row is None:
                salt = secrets.token_bytes(PASSWORD_SALT_BYTES)
                random_password = secrets.token_urlsafe(SESSION_TOKEN_BYTES)
                password_hash = self._password_hash(random_password, salt)
                created_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                cursor = connection.execute(
                    """
                    INSERT INTO users
                        (name, email, password_salt, password_hash, google_subject, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (name, email, salt, password_hash, google_subject, created_at),
                )
                user = AuthenticatedUser(int(cursor.lastrowid), name, email)
            else:
                if row["google_subject"] is None:
                    connection.execute(
                        "UPDATE users SET google_subject = ? WHERE id = ?",
                        (google_subject, row["id"]),
                    )
                user = AuthenticatedUser(int(row["id"]), row["name"], row["email"])

            connection.execute(
                "DELETE FROM auth_sessions WHERE expires_at <= ?", (int(time.time()),)
            )
            token = self._create_session(connection, user.id)
        return user, token

    def get_user_for_session(self, token: str) -> AuthenticatedUser | None:
        """Resolve a live opaque token without ever storing the token itself."""
        token_hash = self._token_hash(token)
        now = int(time.time())
        with self._connection() as connection:
            row = connection.execute(
                """
                SELECT users.id, users.name, users.email, auth_sessions.expires_at
                FROM auth_sessions
                JOIN users ON users.id = auth_sessions.user_id
                WHERE auth_sessions.token_hash = ?
                """,
                (token_hash,),
            ).fetchone()
            if row is None:
                return None
            if int(row["expires_at"]) <= now:
                connection.execute(
                    "DELETE FROM auth_sessions WHERE token_hash = ?", (token_hash,)
                )
                return None
        return AuthenticatedUser(int(row["id"]), row["name"], row["email"])

    def revoke_session(self, token: str) -> None:
        """Revoke one browser session."""
        with self._connection() as connection:
            connection.execute(
                "DELETE FROM auth_sessions WHERE token_hash = ?",
                (self._token_hash(token),),
            )

    def set_interview_owner(self, session_id: str, user_id: int) -> None:
        """Bind an interview to the authenticated user who created it."""
        with self._connection() as connection:
            connection.execute(
                "INSERT INTO interview_sessions (session_id, user_id) VALUES (?, ?)",
                (session_id, user_id),
            )

    def get_interview_owner(self, session_id: str) -> int | None:
        """Return the owning account id, if this is a tracked interview."""
        with self._connection() as connection:
            row = connection.execute(
                "SELECT user_id FROM interview_sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
        return int(row["user_id"]) if row else None
