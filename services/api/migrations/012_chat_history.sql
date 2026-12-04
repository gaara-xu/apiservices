-- 群历史删除版本用于通知 SSE 客户端重新同步
ALTER TABLE agent_chat_rooms ADD COLUMN history_revision BIGINT UNSIGNED NOT NULL DEFAULT 0
