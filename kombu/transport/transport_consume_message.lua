-- Lua script for atomic message consumption from sorted set queues.
-- Pops the highest-priority message across multiple queues, refreshes the
-- messages_index score for visibility timeout tracking, and returns the
-- message data, all in a single atomic operation.
--
-- Handles expired message hashes (x-message-ttl) by cleaning up the index
-- entry and trying the next message.
--
-- KEYS: [queue:q1, queue:q2, ...] queue sorted set keys (with global_keyprefix applied)
-- ARGV: [1] = global_keyprefix, [2] = message_key_prefix,
--       [3] = seconds until the visibility deadline, by the clock of the server,
--       [4] = messages_index_prefix, [5] = max messages to return,
--       [6] = '1' to delete what is returned, for a caller that will not ack it,
--       [7] = key that notes what this call took, or '', [8] = id of this call,
--       [9] = seconds to keep that note,
--       [10..9+N] = queue_name_1, queue_name_2, ... (raw names, in KEYS order)
--       [10+N..12+N] = optional: key, score and tag of a message that BZMPOP took off
--             its queue. It goes back first, so that it is claimed like any other.
-- Returns: a flat {queue_name, delivery_tag, payload, delivery_count, score, ...}
-- of up to `max messages` groups, or nil when nothing was available at all. The
-- score is the one the tag was popped at, so a restore puts it back in place.

local global_keyprefix = ARGV[1]
local message_key_prefix = ARGV[2]
local time_result = redis.call('TIME')
local new_queue_at = tonumber(time_result[1]) + tonumber(time_result[2]) / 1000000 + tonumber(ARGV[3])
local messages_index_prefix = ARGV[4]
local wanted = tonumber(ARGV[5])
local delete = ARGV[6] == '1'
local num_queues = #KEYS
local max_attempts = 100 + wanted
local out = {}
local note = {ARGV[8]}
local found = 0

if ARGV[10 + num_queues] then
    redis.call('ZADD', ARGV[10 + num_queues], 'NX', ARGV[11 + num_queues], ARGV[12 + num_queues])
end

for _attempt = 1, max_attempts do
    -- Find the queue with the lowest minimum score (highest priority message)
    local best_score = nil
    local best_idx = nil
    for i = 1, num_queues do
        local peek = redis.call('ZRANGE', KEYS[i], 0, 0, 'WITHSCORES')
        if #peek > 0 then
            local score = tonumber(peek[2])
            if not best_score or score < best_score then
                best_score = score
                best_idx = i
            end
        end
    end

    if not best_idx then
        break  -- All queues empty
    end

    -- Atomically pop from the best queue
    local result = redis.call('ZPOPMIN', KEYS[best_idx], 1)
    if #result == 0 then
        break  -- Shouldn't happen inside Lua, but be safe
    end

    local tag = result[1]
    local queue_name = ARGV[9 + best_idx]

    -- Fetch message data
    local message_key = global_keyprefix .. message_key_prefix .. tag
    local fields = redis.call('HMGET', message_key, 'payload', 'delivery_count')
    local index_key = global_keyprefix .. messages_index_prefix .. queue_name

    if fields[1] then
        if delete then
            redis.call('ZREM', index_key, tag)
            redis.call('DEL', message_key)
        else
            -- Valid message: set the messages_index score for visibility timeout.
            -- Not 'XX': an entry missing here would leave the message delivered with
            -- nothing tracking it, so a worker crash would lose it permanently. The
            -- guard bought nothing anyway, since this runs only after HMGET confirmed
            -- the hash exists and the whole script is atomic.
            redis.call('ZADD', index_key, new_queue_at, tag)
        end
        out[#out + 1] = queue_name
        out[#out + 1] = tag
        out[#out + 1] = fields[1]
        out[#out + 1] = fields[2] or '0'
        out[#out + 1] = result[2]
        note[#note + 1] = tag
        found = found + 1
        if found >= wanted then
            break
        end
    else
        -- Message hash expired (x-message-ttl): clean up index and try next
        redis.call('ZREM', index_key, tag)
    end
end

if found == 0 then
    return nil  -- Nothing available
end

-- When this answer gets lost with the connection, the program can still give the
-- messages back.
if ARGV[7] ~= '' then
    redis.call('SET', ARGV[7], table.concat(note, ' '), 'EX', ARGV[9])
end

return out
