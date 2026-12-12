-- 音乐曲库元数据索引、歌词模糊检索索引与歌单表
CREATE TABLE IF NOT EXISTS music_tracks (
  id CHAR(36) PRIMARY KEY,
  rel_path VARCHAR(512) NOT NULL,
  rel_path_hash CHAR(64) NOT NULL,
  lyric_rel_path VARCHAR(512) NULL,
  title VARCHAR(255) NOT NULL DEFAULT '',
  artist VARCHAR(255) NOT NULL DEFAULT '',
  album VARCHAR(255) NOT NULL DEFAULT '',
  source VARCHAR(64) NOT NULL DEFAULT 'local',
  ext VARCHAR(16) NOT NULL DEFAULT 'mp3',
  size_bytes BIGINT UNSIGNED NOT NULL DEFAULT 0,
  duration_sec DOUBLE NULL,
  file_mtime_ns BIGINT NOT NULL DEFAULT 0,
  lyric_text MEDIUMTEXT NULL,
  lyric_lines_json MEDIUMTEXT NULL,
  title_pinyin VARCHAR(1024) NOT NULL DEFAULT '',
  title_initials VARCHAR(255) NOT NULL DEFAULT '',
  artist_pinyin VARCHAR(1024) NOT NULL DEFAULT '',
  lyric_pinyin MEDIUMTEXT NULL,
  created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  UNIQUE KEY uk_music_rel_path_hash (rel_path_hash),
  INDEX idx_music_updated (updated_at, id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS music_playlists (
  id BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
  name VARCHAR(128) NOT NULL,
  description VARCHAR(512) NOT NULL DEFAULT '',
  created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  UNIQUE KEY uk_music_playlist_name (name)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS music_playlist_items (
  playlist_id BIGINT UNSIGNED NOT NULL,
  track_id CHAR(36) NOT NULL,
  position INT NOT NULL DEFAULT 0,
  added_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (playlist_id, track_id),
  INDEX idx_playlist_pos (playlist_id, position, added_at),
  CONSTRAINT fk_music_playlist_item_playlist FOREIGN KEY (playlist_id) REFERENCES music_playlists(id) ON DELETE CASCADE,
  CONSTRAINT fk_music_playlist_item_track FOREIGN KEY (track_id) REFERENCES music_tracks(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
