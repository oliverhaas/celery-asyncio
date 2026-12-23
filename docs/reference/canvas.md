# Canvas (Workflows)

Canvas primitives for composing task workflows.

## Signature

::: celery.canvas.Signature
    options:
      members:
        - __init__
        - delay
        - apply_async
        - apply
        - set
        - clone
        - link
        - link_error
        - freeze

## chain

`chain.link()` and the `link` option go to the last step of the chain. When that
is a group, every task of the group calls the link with its own result, so it
runs once for each of them. Add the callback as another step, `chain | callback`,
to run it once with all results.

::: celery.canvas._chain
    options:
      show_root_heading: true
      heading_level: 2
      show_root_full_path: false

## group

::: celery.canvas.group
    options:
      members:
        - __init__
        - apply_async
        - apply

## chord

`chord.apply_async()` accepts `link` and `link_error`, and the chord's own
`link` and `link_error` options set with `.set()` work the same way. Both go to
the body only, as with `chord.link()` and `chord.link_error()`:

- `link` is linked to the body the same way `chord.link()` links it. With a
  group body it goes on the first task of the group.
- `link_error` is added to the body's options or, when the body is a group, to
  each of its tasks, so the tasks keep their own errbacks. If the group has
  its own `link_error`, which replaces those of its tasks when it runs, it is
  added there instead.
- `task_allow_error_cb_on_chord_header` does not apply to the option form: an
  errback passed as `link_error` is not added to the header tasks.

When a header task fails and the body is a group, each task of the group calls
its own errbacks and those of the group, each errback once. A chord in the
group calls those of its body, and a chain those linked to the chain itself.

::: celery.canvas._chord
    options:
      show_root_heading: true
      heading_level: 2
      show_root_full_path: false

## chunks

::: celery.canvas.chunks

## Helpers

::: celery.canvas.signature

::: celery.canvas.maybe_signature
