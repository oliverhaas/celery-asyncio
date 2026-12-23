# Exchanges and Queues

Exchanges, queues and bindings describe the broker topology a producer
publishes into and a consumer reads from.

## Exchange

::: kombu.entity.Exchange

## Queue

::: kombu.entity.Queue

## binding

A queue can have several bindings, to one exchange or to more:

```python
media = Exchange("media", type="topic")
queue = Queue("media", [binding(media, "video.#"), binding(media, "image.#")])
```

::: kombu.entity.binding
