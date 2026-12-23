# Originally from Celery by Ask Solem & contributors (BSD-3-Clause)
# https://github.com/celery/celery
import functools

from asgiref.sync import sync_to_async

from celery.app.task import Task


class DjangoTask(Task):
    """
    Extend the base :class:`~celery.app.task.Task` for Django.

    Provide a nicer API to trigger tasks at the end of the DB transaction.
    """

    def delay_on_commit(self, *args, **kwargs) -> None:
        """Call :meth:`~celery.app.task.Task.delay` with Django's ``on_commit()``."""
        # Imported here, not at module level: Django is an optional
        # dependency, and importing this module was enough to fail without it.
        from django.db import transaction

        transaction.on_commit(functools.partial(self.delay, *args, **kwargs))

    def apply_async_on_commit(self, *args, **kwargs) -> None:
        """Call :meth:`~celery.app.task.Task.apply_async` with Django's ``on_commit()``."""
        from django.db import transaction

        transaction.on_commit(functools.partial(self.apply_async, *args, **kwargs))

    async def adelay_on_commit(self, *args, **kwargs) -> None:
        """Call :meth:`delay_on_commit` from async code, in the thread of the ORM calls."""
        await sync_to_async(self.delay_on_commit)(*args, **kwargs)

    async def aapply_async_on_commit(self, *args, **kwargs) -> None:
        """Call :meth:`apply_async_on_commit` from async code, in the thread of the ORM calls."""
        await sync_to_async(self.apply_async_on_commit)(*args, **kwargs)
