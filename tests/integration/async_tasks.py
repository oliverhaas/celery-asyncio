"""``async def`` twins of the test tasks that sleep or call Celery themselves, for TEST_ASYNC=1.

``tasks.shared_task`` looks them up by name and keeps the options of the sync task.
"""

import asyncio

from celery import chain, chord, group
from celery.canvas import signature

from . import tasks


async def add(x, y, z=None):
    return x + y + z if z else x + y


async def chain_add(x, y):
    await (tasks.add.s(x, x) | tasks.add.s(y)).aapply_async()


async def chord_add(x, y):
    await chord(tasks.add.s(x, x), tasks.add.s(y)).aapply_async()


async def delayed_sum(numbers, pause_time=1):
    await asyncio.sleep(pause_time)
    return sum(numbers)


async def delayed_sum_with_soft_guard(numbers, pause_time=1):
    try:
        await asyncio.sleep(pause_time)
        return sum(numbers)
    except asyncio.CancelledError:
        return 0


async def add_replaced(self, x, y):
    raise await self.areplace(tasks.add.s(x, y))


async def replace_with(self, sig):
    return await self.areplace(self.app.signature(sig))


def _chain_with_echo(last, link, link_msg, args):
    c = chain(tasks.identity.s(*args), last)
    echo = tasks.redis_echo.s()
    if link_msg is not None:
        echo = tasks.redis_echo.si(link_msg)
    getattr(c, link)(echo)
    return c


async def replace_with_chain(self, *args, link_msg=None):
    return await self.areplace(_chain_with_echo(tasks.identity.s(), "link", link_msg, args))


async def replace_with_chain_which_raises(self, *args, link_msg=None):
    return await self.areplace(_chain_with_echo(tasks.raise_error.s(), "link_error", link_msg, args))


async def replace_with_empty_chain(self, *_):
    return await self.areplace(chain())


async def add_to_all(self, nums, val):
    raise await self.areplace(group(tasks.add.s(num, val) for num in nums))


async def add_to_all_to_chord(self, nums, val):
    for num in nums:
        await self.aadd_to_chord(tasks.add.s(num, val))
    return 0


async def add_chord_to_chord(self, nums, val):
    await self.aadd_to_chord(group(tasks.add.s(num, val) for num in nums) | tasks.tsum.s())
    return 0


async def sleeping(i, **_):
    await asyncio.sleep(i)


async def retry(self, return_value=None):
    if return_value:
        attempt = getattr(self, "attempt", 0)
        if attempt >= 3:
            del self.attempt
            return return_value
        self.attempt = attempt + 1
    raise await self.aretry(exc=tasks.ExpectedException(), countdown=5)


async def retry_unpickleable(self, foo, bar, *, retry_kwargs):
    raise await self.aretry(exc=tasks.UnpickleableException(foo, bar), **retry_kwargs)


async def retry_once(self, *args, expires=None, max_retries=1, countdown=0.1):
    if self.request.retries:
        return self.request.retries
    raise await self.aretry(countdown=countdown, expires=expires, max_retries=max_retries)


async def retry_once_priority(self, *args, expires=60.0, max_retries=1, countdown=0.1):
    if self.request.retries:
        return self.request.delivery_info["priority"]
    raise await self.aretry(countdown=countdown, max_retries=max_retries)


async def retry_once_headers(self, *args, max_retries=1, countdown=0.1):
    if self.request.retries:
        return self.request.headers
    raise await self.aretry(countdown=countdown, max_retries=max_retries)


async def second_order_replace1(self, state=False):
    if state:
        await tasks.redis_echo("Out A")
        return
    await tasks.redis_echo("In A")
    raise await self.areplace(chain(tasks.second_order_replace2.s(), tasks.second_order_replace1.si(state=True)))


async def second_order_replace2(self, state=False):
    if state:
        await tasks.redis_echo("Out B")
        return
    await tasks.redis_echo("In B")
    raise await self.areplace(chain(tasks.redis_echo.s("In/Out C"), tasks.second_order_replace2.si(state=True)))


async def build_chain_inside_task(self):
    c = tasks.add.s(1, 1) | tasks.add.s(2) | group(tasks.add.s(3), tasks.add.s(4)) | tasks.add.s(5)
    return await c.aapply_async()


async def fail_replaced(self, *args):
    raise await self.areplace(tasks.fail.si(*args))


async def errback_old_style(request_id):
    await tasks.redis_count(request_id)
    return request_id


async def errback_new_style(request, exc, tb):
    await tasks.redis_count(request.id)
    return request.id


async def replace_with_stamped_task(self, replace_with=None):
    await self.areplace(signature(replace_with or tasks.replaced_with_me.s()))
