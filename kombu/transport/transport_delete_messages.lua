-- Lua script for deleting messages, one batch per call.
--
-- KEYS: [1] = the sorted set to take messages from: queue:{queue}, or messages_index:{queue}
--       [2] = the other one of the two (global_keyprefix applied)
-- ARGV: [1] = batch size, [2] = message key prefix (global_keyprefix applied),
--       [3] = '' to take whatever is in KEYS[1] until it is empty,
--             or a ZSCAN cursor to go over the index and take only delayed messages,
--             which leaves the ones that a consumer holds
-- Returns: {messages deleted, next cursor}, where '0' is the end.

local cursor = ARGV[3]
local tags = {}
if cursor == '' then
    local popped = redis.call('ZPOPMIN', KEYS[1], ARGV[1])
    for i = 1, #popped, 2 do
        tags[#tags + 1] = popped[i]
    end
    if redis.call('EXISTS', KEYS[1]) == 0 then
        cursor = '0'
    end
else
    local page = redis.call('ZSCAN', KEYS[1], cursor, 'COUNT', ARGV[1])
    cursor = page[1]
    for i = 1, #page[2], 2 do
        if redis.call('HGET', ARGV[2] .. page[2][i], 'native_delayed') == '1' then
            tags[#tags + 1] = page[2][i]
        end
    end
end

local deleted = 0
for _, tag in ipairs(tags) do
    redis.call('ZREM', KEYS[1], tag)
    redis.call('ZREM', KEYS[2], tag)
    deleted = deleted + redis.call('DEL', ARGV[2] .. tag)
end
return {deleted, cursor}
