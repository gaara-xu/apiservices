-- 扩展歌曲总表 music_tracks：持久化记录所属歌单列表、音质参数、歌词来源、喜欢状态、播放统计、标签与备注
ALTER TABLE music_tracks
  ADD COLUMN playlist_ids_json TEXT NULL AFTER source,
  ADD COLUMN bitrate_kbps INT UNSIGNED NULL AFTER duration_sec,
  ADD COLUMN sample_rate_hz INT UNSIGNED NULL AFTER bitrate_kbps,
  ADD COLUMN lyric_source VARCHAR(64) NOT NULL DEFAULT '' AFTER lyric_rel_path,
  ADD COLUMN favorite TINYINT(1) NOT NULL DEFAULT 0 AFTER lyric_source,
  ADD COLUMN play_count INT UNSIGNED NOT NULL DEFAULT 0 AFTER favorite,
  ADD COLUMN last_played_at DATETIME NULL AFTER play_count,
  ADD COLUMN tags VARCHAR(512) NOT NULL DEFAULT '' AFTER last_played_at,
  ADD COLUMN note VARCHAR(512) NOT NULL DEFAULT '' AFTER tags,
  ADD INDEX idx_music_favorite (favorite, updated_at);

ALTER TABLE music_playlist_items
  ADD INDEX idx_music_playlist_track (track_id, playlist_id);

UPDATE music_tracks t
SET playlist_ids_json = COALESCE(
  (SELECT CONCAT('[', GROUP_CONCAT(i.playlist_id ORDER BY i.playlist_id ASC SEPARATOR ','), ']')
   FROM music_playlist_items i
   WHERE i.track_id = t.id),
  '[]'
);
