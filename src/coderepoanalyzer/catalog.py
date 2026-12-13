"""What the outside world looks like: a small catalogue mapping well-known libraries to the kind of
I/O they perform. This is what turns "calls sqlalchemy" into "OUTPUT: database".

It is deliberately a plain table: extend it for the stack you are looking at.
"""
from __future__ import annotations

import sys

# Python: longest dotted-prefix match wins
PY_IO = {
    "requests": "http", "httpx": "http", "aiohttp": "http", "urllib3": "http", "urllib.request": "http",
    "http.client": "http",
    "sqlalchemy": "db", "psycopg2": "db", "psycopg": "db", "asyncpg": "db", "pymysql": "db",
    "MySQLdb": "db", "mysql": "db", "sqlite3": "db", "django.db": "db", "peewee": "db",
    "tortoise": "db", "sqlmodel": "db", "databases": "db", "alembic": "db", "flask_sqlalchemy": "db",
    "pymongo": "db", "motor": "db", "mongoengine": "db", "beanie": "db", "cassandra": "db", "neo4j": "db",
    "azure.cosmos": "db", "elasticsearch": "search", "opensearchpy": "search",
    "redis": "cache", "aioredis": "cache", "pymemcache": "cache", "memcache": "cache",
    "django.core.cache": "cache",
    "boto3": "aws", "botocore": "aws", "aiobotocore": "aws", "azure": "azure", "google.cloud": "gcp",
    "kafka": "queue", "confluent_kafka": "queue", "aiokafka": "queue", "pika": "queue", "aio_pika": "queue",
    "celery": "queue", "kombu": "queue", "nats": "queue", "azure.servicebus": "queue",
    "smtplib": "email", "sendgrid": "email", "django.core.mail": "email", "emails": "email",
    "subprocess": "process", "socket": "net", "paramiko": "net", "ftplib": "net", "grpc": "rpc",
    "openai": "llm", "anthropic": "llm", "langchain": "llm", "langgraph": "llm",
    "stripe": "saas", "twilio": "saas",
}

# Java: package prefixes
JAVA_IO = {
    "java.sql": "db", "javax.sql": "db", "javax.persistence": "db", "jakarta.persistence": "db",
    "org.hibernate": "db", "org.springframework.data.jpa": "db", "org.springframework.data.repository": "db",
    "org.springframework.jdbc": "db", "org.springframework.data.mongodb": "db",
    "org.springframework.data.cassandra": "db",
    "com.mongodb": "db", "org.jooq": "db", "org.mybatis": "db", "org.apache.ibatis": "db",
    "com.azure.cosmos": "db", "org.springframework.data.elasticsearch": "search",
    "org.springframework.data.redis": "cache", "redis.clients": "cache", "io.lettuce": "cache",
    "org.springframework.cache": "cache", "javax.cache": "cache",
    "java.net.http": "http", "org.springframework.web.client": "http",
    "org.springframework.web.reactive.function.client": "http", "okhttp3": "http",
    "org.apache.http": "http", "org.apache.hc": "http", "feign": "http", "retrofit2": "http",
    "org.springframework.cloud.openfeign": "http",
    "software.amazon.awssdk": "aws", "com.amazonaws": "aws", "com.azure": "azure",
    "com.microsoft.azure": "azure", "com.google.cloud": "gcp",
    "org.apache.kafka": "queue", "org.springframework.kafka": "queue", "org.springframework.amqp": "queue",
    "com.rabbitmq": "queue", "javax.jms": "queue", "jakarta.jms": "queue", "org.springframework.jms": "queue",
    "javax.mail": "email", "jakarta.mail": "email", "org.springframework.mail": "email",
    "java.nio.file": "fs", "io.grpc": "rpc",
}

IO_LABEL = {
    "db": "database", "cache": "cache", "http": "HTTP out", "queue": "queue / events", "aws": "AWS",
    "azure": "Azure", "gcp": "Google Cloud", "search": "search index", "email": "email",
    "fs": "file system", "process": "subprocess", "net": "network", "rpc": "RPC", "llm": "LLM API",
    "saas": "SaaS API",
}

_FALLBACK_STDLIB = (
    "abc argparse array ast asyncio base64 bisect builtins calendar collections concurrent contextlib "
    "copy csv ctypes dataclasses datetime decimal difflib dis email enum errno functools gc getpass "
    "glob gzip hashlib heapq hmac html http importlib inspect io ipaddress itertools json logging math "
    "mimetypes multiprocessing numbers operator os pathlib pickle platform pprint queue random re "
    "secrets select shlex shutil signal socket sqlite3 ssl stat statistics string struct subprocess "
    "sys tempfile textwrap threading time timeit traceback types typing unittest urllib uuid warnings "
    "weakref xml zipfile zlib zoneinfo smtplib ftplib"
).split()
STDLIB = frozenset(getattr(sys, "stdlib_module_names", ()) or _FALLBACK_STDLIB) | {"__future__"}


def _prefix_match(dotted: str, table: dict):
    parts = dotted.split(".")
    for i in range(len(parts), 0, -1):
        key = ".".join(parts[:i])
        if key in table:
            return key
    return None


def py_external(dotted: str):
    """Graph node name for an external Python reference, or None to ignore it (plain stdlib)."""
    key = _prefix_match(dotted, PY_IO)
    if key:
        return key
    top = dotted.split(".", 1)[0]
    if top in STDLIB or not top:
        return None
    return top


def java_external(fqn: str):
    """Graph node name (a package) for an external Java type, or None to ignore it (java.lang etc.)."""
    if fqn.startswith("?."):
        return None
    key = _prefix_match(fqn, JAVA_IO)
    pkg = fqn.rsplit(".", 1)[0] if "." in fqn else ""
    # keep the package of the type: strip trailing CamelCase segments (nested types)
    parts = fqn.split(".")
    while len(parts) > 1 and parts[-1][:1].isupper():
        parts.pop()
    pkg = ".".join(parts) if parts and not parts[-1][:1].isupper() else pkg
    if key and not pkg.startswith(key):
        pkg = key
    if not pkg:
        return None
    if pkg.startswith("java.") and not key:
        return None
    return pkg


def io_category(name: str, lang: str):
    table = PY_IO if lang == "python" else JAVA_IO
    key = _prefix_match(name, table)
    return table[key] if key else None
