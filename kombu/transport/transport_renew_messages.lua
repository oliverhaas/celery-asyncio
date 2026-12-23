-- Lua script for renewing the TTL of the messages of a queue with x-expires.
-- One call does one portion, so a large backlog never blocks Redis for long.
--
-- Many channels refresh the same queue, and one renewal serves them all: the
-- first call of a pass gives up when the marker is there. The marker holds the
-- TTL that was given, so a process with a longer x-expires still renews. A pass
-- that breaks off leaves a marker with a short TTL, and the next channel starts
-- over.
--
-- The index holds the waiting, the delayed and the unacked messages. GT leaves
-- a message without a TTL alone and never shortens one.
--
-- KEYS: [1] = messages_index:{queue}, [2] = messages_renewed:{queue} (the marker)
-- ARGV: [1] = cursor ('0' starts a pass), [2] = messages to do per call,
--       [3] = message TTL in ms, [4] = message key prefix (global_keyprefix applied),
--       [5] = TTL of the marker after a pass in ms, [6] = and during one
-- Returns the next cursor, '0' when there is nothing left to do.

local cursor = ARGV[1]
if cursor == '0' then
    local renewed = tonumber(redis.call('GET', KEYS[2]) or 0)
    if renewed >= tonumber(ARGV[3]) or redis.call('EXISTS', KEYS[1]) == 0 then
        return '0'
    end
end

local page = redis.call('ZSCAN', KEYS[1], cursor, 'COUNT', ARGV[2])
-- Members and scores take turns.
for i = 1, #page[2], 2 do
    redis.call('PEXPIRE', ARGV[4] .. page[2][i], ARGV[3], 'GT')
end
redis.call('SET', KEYS[2], ARGV[3], 'PX', page[1] == '0' and ARGV[5] or ARGV[6])
return page[1]
