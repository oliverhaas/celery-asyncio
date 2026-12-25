-- Lua script for copying the binding table that 6.0.0a9 or an older version wrote.
--
-- Its key has the name that Celery gives to a set of its own, so Celery failed in
-- the same database. The old table stays, as processes of the old version may still
-- run. A note keeps it from being read again: what was unbound since must stay so.
--
-- KEYS: [1] = _kombu.bindings.{exchange}, [2] = _kombu.binding.{exchange}, the old table,
--       [3] = _kombu.taken_over, the exchanges whose old table was read
--       (all with global_keyprefix applied)
-- ARGV: [1] = exchange
-- Returns the number of bindings in the old table, 0 if there is nothing to take over.

-- A plain set belongs to Celery.
if redis.call('TYPE', KEYS[2])['ok'] ~= 'zset' or redis.call('ZADD', KEYS[3], 'NX', 0, ARGV[1]) == 0 then
    return 0
end

local old = redis.call('ZRANGE', KEYS[2], 0, -1, 'WITHSCORES')
for i = 1, #old, 2 do
    redis.call('ZADD', KEYS[1], 'GT', old[i + 1], old[i])
end
return #old / 2
