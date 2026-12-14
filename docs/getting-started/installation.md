# Installation

## Requirements

- Python 3.14+
- Valkey 8+, Redis 7+, RabbitMQ 4+ or PostgreSQL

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
```

## C parser extras

The pure-Python protocol parsers are the default. These swap in the C ones:

```console
uv add celery-asyncio[libvalkey]   # valkey
uv add celery-asyncio[hiredis]     # redis
```
