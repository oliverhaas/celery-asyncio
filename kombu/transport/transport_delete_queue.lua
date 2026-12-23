-- Lua script for deleting a queue, for all or when its last consumer leaves.
-- Its messages move aside in one step, so that a queue of the same name that
-- somebody declares meanwhile keeps its own. The caller deletes them in batches.
--
-- KEYS: [1] = queue:{queue}, [2] = messages_index:{queue}, [3] = messages_renewed:{queue},
--       [4] = _kombu.queue_consumers.{queue}, a sorted set of channels with the time they count as gone,
--       [5] = new name for KEYS[1], [6] = new name for KEYS[2],
--       [7...] = binding tables (all with global_keyprefix applied)
-- ARGV: [1] = the consumer that leaves ('' = delete the queue in any case),
--       [2] = TTL in seconds for what moved aside, should the caller not finish,
--       [3...] = the member to remove from each binding table
-- Returns: the number of waiting messages, -1 if other consumers keep the queue.

if ARGV[1] ~= '' then
    redis.call('ZREM', KEYS[4], ARGV[1])
    redis.call('ZREMRANGEBYSCORE', KEYS[4], '-inf', redis.call('TIME')[1])
    if redis.call('EXISTS', KEYS[4]) == 1 then
        return -1
    end
end

local size = redis.call('ZCARD', KEYS[1])
for i = 1, 2 do
    if redis.call('EXISTS', KEYS[i]) == 1 then
        redis.call('RENAME', KEYS[i], KEYS[i + 4])
        redis.call('EXPIRE', KEYS[i + 4], ARGV[2])
    end
end
redis.call('DEL', KEYS[3], KEYS[4])
for i = 7, #KEYS do
    -- The table is a plain set when an older version wrote it.
    if type(redis.pcall('ZREM', KEYS[i], ARGV[i - 4])) == 'table' then
        redis.call('SREM', KEYS[i], ARGV[i - 4])
    end
end
return size
