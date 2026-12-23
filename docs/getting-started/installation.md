# Installation

## Requirements

- Python 3.14+
- Valkey 8+, Redis 7+, RabbitMQ 4+ or PostgreSQL

Uninstall `celery` and `kombu` first. celery-asyncio brings both packages itself,
see the [migration guide](migration.md#installation).

## Install with uv

```console
uv add celery-asyncio
```

## Install with pip

```console
pip install celery-asyncio
```

## Transport extras

```console
# Valkey/Redis transport (recommended)
uv add celery-asyncio[valkey]
# or: uv add celery-asyncio[redis]

# AMQP transport (RabbitMQ)
uv add celery-asyncio[amqp]

# PostgreSQL transport and result backend
uv add celery-asyncio[postgres]
```

## Optional extras

```console
# Django integration
uv add celery-asyncio[django]

# Serializers
uv add celery-asyncio[msgpack]
uv add celery-asyncio[yaml]

# Brotli compression
uv add celery-asyncio[brotli]

# solar() schedules
uv add celery-asyncio[solar]

# Tracebacks of the worker in the errors of get()
uv add celery-asyncio[tblib]

# pytest fixtures
uv add celery-asyncio[pytest]

# What Flower needs. Flower itself: uv pip install flower --no-deps
uv add celery-asyncio[flower]
```

## C parser extras

The pure-Python protocol parsers are the default. These swap in the C ones:

```console
uv add celery-asyncio[libvalkey]   # valkey
uv add celery-asyncio[hiredis]     # redis
```
