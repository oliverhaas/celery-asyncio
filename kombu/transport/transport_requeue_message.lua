-- Lua script for requeuing a single rejected message to its queue.
-- Counts the redelivery and adds to queue with appropriate score.
-- Uses routing_key from the hash as the queue name.
-- KEYS: [1] = message_key
-- ARGV: [1] = leftmost (1 or 0): to the head of its priority instead of the end,
--       [2] = priority_multiplier, [3] = message TTL in ms (-1 = none),
--       [4] = global_keyprefix, [5] = queue_key_prefix, [6] = message_key_prefix,
--       [7] = visibility_margin (visibility_timeout + requeue_check_interval),
--       [8] = messages_index_prefix, [9] = delivery_limit (-1 = no limit),
--       [10] = '0' for a channel that closes: a second delivery is marked as one,
--              but a worker that restarts often must not use up the limit
-- Returns: 1 if requeued, 0 if message not found,
--          -1 if dropped at the delivery limit

local message_key = KEYS[1]
local leftmost = tonumber(ARGV[1]) == 1
local priority_multiplier = tonumber(ARGV[2])
local message_ttl = tonumber(ARGV[3])
local global_keyprefix = ARGV[4]
local queue_key_prefix = ARGV[5]
local message_key_prefix = ARGV[6]
local visibility_margin = tonumber(ARGV[7])
local messages_index_prefix = ARGV[8]
local delivery_limit = tonumber(ARGV[9])

-- Get priority and routing_key (queue) from hash
local fields = redis.call('HMGET', message_key, 'priority', 'routing_key')
local priority = fields[1]
local routing_key = fields[2]
if not priority or not routing_key then
    return 0
end

-- Get current time
local now_result = redis.call('TIME')
local now_sec = tonumber(now_result[1])
local now_ms = now_sec * 1000 + math.floor(tonumber(now_result[2]) / 1000)

local score = (255 - tonumber(priority)) * priority_multiplier + (leftmost and 0 or now_ms)

-- Add to queue (routing_key with global prefix and queue: prefix).
-- NX reports whether the tag was actually absent, exactly as in the sweep:
-- when enqueue_due_messages already re-enqueued after VT expiry, the existing
-- entry stays undisturbed and the sweep already counted that redelivery, so
-- counting it again here would inflate delivery_count.
local queue_key = global_keyprefix .. queue_key_prefix .. routing_key
-- Extract delivery tag by stripping the known prefix (global_keyprefix + message_key_prefix)
local tag = string.sub(message_key, #global_keyprefix + #message_key_prefix + 1)
local restored = redis.call('ZADD', queue_key, 'NX', score, tag) == 1
local index_key = global_keyprefix .. messages_index_prefix .. routing_key

if restored then
    -- Reject-with-requeue is a redelivery just like a visibility timeout
    -- restore, and this is the counter the AMQP redelivered flag is derived
    -- from at consume time.
    local counted = ARGV[10] == '1'
    local delivery_count = tonumber(redis.call('HGET', message_key, 'delivery_count') or 0)
    if counted or delivery_count == 0 then
        delivery_count = redis.call('HINCRBY', message_key, 'delivery_count', 1)
    end

    -- Enforce the limit with the sweep's counting: delivery_count counts
    -- redeliveries and is 0 on the first delivery, so reaching the limit here
    -- means the requeue would start attempt limit+1. The sweep cannot catch a
    -- live reject loop, because every consume re-stamps the index deadline and
    -- the entry never comes due there, which is why the check runs here too.
    if counted and delivery_limit >= 0 and delivery_count >= delivery_limit then
        redis.call('ZREM', index_key, tag)
        redis.call('ZREM', queue_key, tag)
        redis.call('DEL', message_key)
        return -1
    end
end

if message_ttl >= 0 then
    redis.call('PEXPIRE', message_key, message_ttl)
end

redis.call('ZADD', index_key, now_sec + visibility_margin, tag)

return 1
