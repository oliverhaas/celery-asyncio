-- Lua script for putting one message into one queue, once per publish.
-- A publish whose reply got lost is sent again and may find its message there
-- already, or taken and finished by a worker. So the script notes the id of the
-- publish. The producer names the ids whose reply it got with a later publish, and
-- they go. What remains is the few publishes in flight, and what a producer left
-- behind when it ended, for as long as ARGV[11] says.
--
-- KEYS: [1] = queue:{queue}, [2] = messages_index:{queue},
--       [3] = _kombu.published, the noted ids, [4] = message:{tag} (global_keyprefix applied),
--       [5] = optional: the binding table that led to this queue
-- ARGV: [1] = delivery tag, [2] = payload, [3] = queue, [4] = priority,
--       [5] = priority_multiplier, [6] = eta in unix seconds (0 = none),
--       [7] = visibility_timeout, [8] = requeue_check_interval,
--       [9] = message TTL in ms, counted from the eta of a delayed message (-1 = none),
--       [10] = id of the publish and the queue ('' = none, always put it),
--       [11] = seconds to remember it, [12] = member of the binding table ('' = none),
--       [13] = x-expires of the queue in ms (-1 = none),
--       [14] = ms that its messages live without a renewal, if they have no TTL (-1 = none),
--       [15...] = ids to forget
-- Returns 1 if the message was put, 0 if it was there before or the queue was
-- unbound meanwhile. A reply to a client that is gone would bring its queue back.

local tag = ARGV[1]
local eta = tonumber(ARGV[6])
local check_interval = tonumber(ARGV[8])
local ttl_ms = tonumber(ARGV[9])
local time_result = redis.call('TIME')
local now = tonumber(time_result[1]) + tonumber(time_result[2]) / 1000000

-- pcall, as the table can be the plain set of an older version.
if ARGV[12] ~= '' and not redis.pcall('ZSCORE', KEYS[5], ARGV[12]) then
    return 0
end
if #ARGV > 14 then
    redis.call('ZREM', KEYS[3], unpack(ARGV, 15))
end
if ARGV[10] ~= '' then
    redis.call('ZREMRANGEBYSCORE', KEYS[3], '-inf', now - tonumber(ARGV[11]))
    if redis.call('ZSCORE', KEYS[3], ARGV[10]) then
        return 0
    end
end

-- The index score is when the sweep picks this up. The sweep looks one check
-- interval ahead, so both branches carry that margin or an eta fires early.
-- A delay longer than the interval waits here, a shorter one at the worker.
local delayed = eta - now > check_interval
if delayed then
    ttl_ms = ttl_ms >= 0 and ttl_ms + math.ceil((eta - now) * 1000) or ttl_ms
    redis.call('ZADD', KEYS[2], eta + check_interval, tag)
else
    -- First, as an error here (the key holds something else) must leave nothing behind.
    local score = (255 - tonumber(ARGV[4])) * tonumber(ARGV[5]) + math.floor(now * 1000)
    redis.call('ZADD', KEYS[1], score, tag)
    redis.call('ZADD', KEYS[2], now + tonumber(ARGV[7]) + check_interval, tag)
end
redis.call(
    'HSET', KEYS[4], 'payload', ARGV[2], 'routing_key', ARGV[3], 'priority', ARGV[4],
    'native_delayed', delayed and 1 or 0, 'eta', ARGV[6], 'delivery_count', 0
)
if ttl_ms >= 0 then
    redis.call('PEXPIRE', KEYS[4], ttl_ms)
elseif ARGV[14] ~= '-1' then
    redis.call('PEXPIRE', KEYS[4], ARGV[14])
end
if ARGV[13] ~= '-1' then
    for i = 1, 2 do
        -- GT declines on a key without a TTL, so that one gets it from NX.
        redis.call('PEXPIRE', KEYS[i], ARGV[13], 'NX')
        redis.call('PEXPIRE', KEYS[i], ARGV[13], 'GT')
    end
end

if ARGV[10] ~= '' then
    redis.call('ZADD', KEYS[3], now, ARGV[10])
    -- A second bound, for many producers that publish once and end: about 10 MB.
    redis.call('ZREMRANGEBYRANK', KEYS[3], 0, -100001)
    redis.call('EXPIRE', KEYS[3], ARGV[11])
end
return 1
