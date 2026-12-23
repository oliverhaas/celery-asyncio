-- Lua script for enqueuing messages whose queue_at time has passed.
-- This handles both delayed messages (first delivery) and timed-out messages (redelivery).
-- Uses per-message hashes: message:{tag} with fields: payload, routing_key, priority, native_delayed, eta, delivery_count
-- For native_delayed messages: set native_delayed=0 (first delivery, not a redelivery)
-- For timed-out messages: increment delivery_count (message was consumed but not acked).
-- A tag that is still in the queue was never delivered, only backlogged, so it is
-- re-dated in the index but neither counted nor dropped.
-- If delivery_limit is set and exceeded, the message is dropped (removed from index, hash deleted).
--
-- One call does one batch, so that a large backlog never blocks Redis for long. The
-- caller repeats it until nothing is due, and then sleeps until the next message is.
-- What is due goes by the clock of the server, the one clock all workers share.
--
-- KEYS: [1] = messages_index:{queue}, [2] = queue:{queue} (global_keyprefix applied)
-- ARGV: [1] = requeue_check_interval, which every queue_at has on top,
--       [2] = batch_limit,
--       [3] = visibility_margin (visibility_timeout + requeue_check_interval,
--             matching what the publish and consume paths write),
--       [4] = priority_multiplier, [5] = message key prefix (global_keyprefix applied),
--       [6] = delivery_limit (-1 = no limit),
--       [7] = dropped_report_limit (max dropped payloads returned)
-- Returns: {total_enqueued, total_dropped, total_redelivered, total_orphaned, dropped_payloads, next_in_ms}
-- dropped_payloads holds the payloads of up to dropped_report_limit dropped
-- messages; the DEL below is their last trace, so they go back for logging.
-- next_in_ms is the time until the next message is due, 0 if one is due now.

local messages_index = KEYS[1]
local queue_key = KEYS[2]
local check_interval = tonumber(ARGV[1])
local visibility_margin = tonumber(ARGV[3])
local priority_multiplier = tonumber(ARGV[4])
local message_key_prefix = ARGV[5]
local delivery_limit = tonumber(ARGV[6])
local dropped_report_limit = tonumber(ARGV[7])
local total_enqueued = 0
local total_dropped = 0
local total_redelivered = 0
local total_orphaned = 0
local dropped_payloads = {}

local time_result = redis.call('TIME')
local now = tonumber(time_result[1]) + tonumber(time_result[2]) / 1000000
local threshold = now + check_interval
-- The margin is part of the deadline because the threshold reaches the same distance
-- into the future; without it every redelivery would be counted one interval early.
local new_queue_at = now + visibility_margin

local due = redis.call('ZRANGEBYSCORE', messages_index, '-inf', threshold, 'LIMIT', 0, ARGV[2])
local in_queue = #due > 0 and redis.call('ZMSCORE', queue_key, unpack(due)) or {}
local dated = {}

for i, tag in ipairs(due) do
    if in_queue[i] then
        -- Backlogged. Without a new date every cycle would look at it again.
        dated[#dated + 1] = new_queue_at
        dated[#dated + 1] = tag
    else
        local message_key = message_key_prefix .. tag
        local fields = redis.call('HMGET', message_key, 'priority', 'eta', 'native_delayed', 'delivery_count')
        if fields[1] then
            local eta_ms = math.floor(tonumber(fields[2] or 0) * 1000)
            local first_delivery = tonumber(fields[3] or 0) == 1
            local delivery_count = tonumber(fields[4] or 0)
            if not first_delivery then
                delivery_count = delivery_count + 1
            end

            -- delivery_count counts redeliveries and is 0 on the first
            -- delivery, so a count that has reached the limit means this
            -- restore would start attempt limit+1. '>=' makes the limit the
            -- number of attempts, as in RabbitMQ.
            if not first_delivery and delivery_limit >= 0 and delivery_count >= delivery_limit then
                if #dropped_payloads < dropped_report_limit then
                    local dropped_payload = redis.call('HGET', message_key, 'payload')
                    if dropped_payload then
                        table.insert(dropped_payloads, dropped_payload)
                    end
                end
                redis.call('ZREM', messages_index, tag)
                redis.call('DEL', message_key)
                total_dropped = total_dropped + 1
            else
                -- A delayed message queues up at its eta, so that a batch of
                -- them keeps its order. Any other goes to the end.
                local score_time_ms = math.floor(now * 1000)
                if first_delivery or eta_ms > score_time_ms then
                    score_time_ms = eta_ms
                end
                redis.call('ZADD', queue_key, (255 - tonumber(fields[1])) * priority_multiplier + score_time_ms, tag)
                if first_delivery then
                    redis.call('HSET', message_key, 'native_delayed', '0')
                else
                    redis.call('HSET', message_key, 'delivery_count', tostring(delivery_count))
                    total_redelivered = total_redelivered + 1
                end
                dated[#dated + 1] = new_queue_at
                dated[#dated + 1] = tag
                total_enqueued = total_enqueued + 1
            end
        else
            -- No message hash = message was already acked/deleted, clean up index
            redis.call('ZREM', messages_index, tag)
            total_orphaned = total_orphaned + 1
        end
    end
end

if #dated > 0 then
    redis.call('ZADD', messages_index, unpack(dated))
end

local next_in = check_interval
local next_entry = redis.call('ZRANGE', messages_index, 0, 0, 'WITHSCORES')
if next_entry[2] then
    next_in = math.max(math.min(tonumber(next_entry[2]) - threshold, check_interval), 0)
end

return {
    total_enqueued, total_dropped, total_redelivered, total_orphaned, dropped_payloads, math.ceil(next_in * 1000),
}
